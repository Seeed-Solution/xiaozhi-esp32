"""Host C++23 tests for real async MCP tool dispatch, session isolation, sleep guard,
OTA/reboot wait bounds, and preconnect backoff.

Compiles real production main/mcp_server.cc, main/mcp_tools.cc (with real std::thread
backing xTaskCreate), and real production main/application.cc function bodies under
BOTH ASan+UBSan and TSan.
"""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[2]


def extract_block(text: str, marker: str) -> str:
    """Extract one braced C++ block starting at marker."""
    start = text.index(marker)
    depth = 0
    for i in range(text.index("{", start), len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise ValueError(f"Unclosed block: {marker}")


def find_compiler():
    compiler = shlex.split(os.environ.get("CXX", "g++"))
    if not compiler or shutil.which(compiler[0]) is None:
        compiler = ["c++"]
    if shutil.which(compiler[0]) is None:
        return None
    return compiler


def write_mcp_stubs(build: Path, app_cc: str):
    advance_gen_fn = extract_block(app_cc, "void Application::AdvanceAudioSessionGeneration()")
    close_channel_fn = extract_block(app_cc, "void Application::CloseAudioChannel()")
    send_for_session_fn = extract_block(
        app_cc, "bool Application::SendMcpMessageForSession("
    )
    send_mcp_fn = extract_block(app_cc, "void Application::SendMcpMessage(std::string payload)")

    stubs = {
        "platform.h": f"""
            #pragma once
            #define _APPLICATION_H_
            #define SETTINGS_H
            #define BOARD_NAME "host-async-test"
            #define HAVE_LVGL 1
            #include <atomic>
            #include <chrono>
            #include <condition_variable>
            #include <cstdint>
            #include <cstdlib>
            #include <cstring>
            #include <deque>
            #include <functional>
            #include <memory>
            #include <mutex>
            #include <string>
            #include <thread>
            #include <utility>
            #include <vector>

            struct HeapMock {{
                std::atomic<size_t> largest_free_block{{64 * 1024}};
                std::atomic<size_t> free_internal{{128 * 1024}};
            }};
            inline HeapMock& GetHeapMock() {{
                static HeapMock mock;
                return mock;
            }}

            struct HostProtocol {{
                std::thread::id main_thread_id = std::this_thread::get_id();
                bool opened = false;
                bool assert_open_on_send = false;
                bool emit_close_callback = false;
                int close_calls = 0;
                std::function<void()> on_closed;
                std::vector<std::string> sent_payloads;

                bool IsAudioChannelOpened() const {{ return opened; }}
                void CloseAudioChannel() {{
                    ++close_calls;
                    opened = false;
                    if (emit_close_callback && on_closed) {{
                        on_closed();
                    }}
                }}
                void SendMcpMessage(const std::string& payload) {{
                    if (std::this_thread::get_id() != main_thread_id) {{
                        std::abort();
                    }}
                    if (assert_open_on_send && !opened) {{
                        std::abort();
                    }}
                    sent_payloads.push_back(payload);
                }}
            }};

            class Application {{
            public:
                std::thread::id main_thread_id = std::this_thread::get_id();
                std::mutex schedule_mu;
                std::condition_variable schedule_cv;
                std::deque<std::function<void()>> pending;
                std::function<void()> after_schedule_hook;
                std::unique_ptr<HostProtocol> protocol_ = std::make_unique<HostProtocol>();
                std::function<void(const std::string&)> mcp_broadcast_callback_;
                std::atomic<uint32_t> audio_session_generation_{{0}};

                static Application& GetInstance() {{
                    static Application app;
                    return app;
                }}
                void Schedule(std::function<void()>&& fn) {{
                    std::function<void()> hook;
                    {{
                        std::lock_guard<std::mutex> lock(schedule_mu);
                        pending.push_back(std::move(fn));
                        hook = after_schedule_hook;
                    }}
                    schedule_cv.notify_all();
                    if (hook) {{
                        hook();
                    }}
                }}
                size_t PendingCount() {{
                    std::lock_guard<std::mutex> lock(schedule_mu);
                    return pending.size();
                }}
                bool DrainOne() {{
                    std::function<void()> task;
                    {{
                        std::lock_guard<std::mutex> lock(schedule_mu);
                        if (pending.empty()) {{
                            return false;
                        }}
                        task = std::move(pending.front());
                        pending.pop_front();
                    }}
                    task();
                    return true;
                }}
                bool DrainPending() {{
                    std::deque<std::function<void()>> tasks;
                    {{
                        std::lock_guard<std::mutex> lock(schedule_mu);
                        tasks.swap(pending);
                    }}
                    bool ran = !tasks.empty();
                    for (auto& task : tasks) {{
                        task();
                    }}
                    return ran;
                }}
                void DrainAll() {{
                    while (DrainPending()) {{
                    }}
                }}
                template <typename Pred>
                bool WaitUntilPending(Pred pred, int timeout_ms = 10000) {{
                    auto deadline =
                        std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
                    std::unique_lock<std::mutex> lock(schedule_mu);
                    return schedule_cv.wait_until(lock, deadline, pred);
                }}
                template <typename Pred>
                bool WaitAndDrainUntil(Pred pred, int timeout_ms = 10000) {{
                    auto deadline =
                        std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
                    while (true) {{
                        DrainAll();
                        if (pred()) {{
                            return true;
                        }}
                        std::unique_lock<std::mutex> lock(schedule_mu);
                        if (pending.empty()) {{
                            schedule_cv.wait_until(
                                lock, deadline,
                                [&]() {{ return !pending.empty() || pred(); }});
                        }}
                        if (pending.empty() && !pred() &&
                            std::chrono::steady_clock::now() >= deadline) {{
                            return false;
                        }}
                    }}
                }}
                bool IsAudioChannelOpened() const {{
                    return protocol_ && protocol_->IsAudioChannelOpened();
                }}
                uint32_t GetAudioSessionGeneration() const {{
                    return audio_session_generation_.load(std::memory_order_acquire);
                }}
                void OpenTestSession() {{
                    if (!protocol_) {{
                        protocol_ = std::make_unique<HostProtocol>();
                    }}
                    protocol_->opened = true;
                    AdvanceAudioSessionGeneration();
                }}
                void AdvanceAudioSessionGeneration();
                void CloseAudioChannel();
                bool SendMcpMessageForSession(const std::string& payload,
                                              uint32_t expected_generation);
                void SendMcpMessage(std::string payload);
                void Reboot() {{ std::abort(); }}
                bool UpgradeFirmware(const std::string&) {{ std::abort(); }}
            }};

            class TaskPriorityReset {{
            public:
                explicit TaskPriorityReset(int) {{}}
            }};

            class Settings {{
            public:
                Settings(const std::string&, bool = false) {{}}
                int GetInt(const std::string&, int fallback) {{ return fallback; }}
                bool GetBool(const std::string&, bool fallback) {{ return fallback; }}
                std::string GetString(const std::string&, const std::string& fallback) {{
                    return fallback;
                }}
                void SetInt(const std::string&, int) {{}}
                void SetString(const std::string&, const std::string&) {{}}
            }};

            inline void vTaskDelay(int) {{ std::abort(); }}
            #define pdMS_TO_TICKS(value) (value)
        """,
        "app_real_methods.cc": f"""
            #include "platform.h"
            #include "esp_log.h"
            #define TAG "AppRealHost"

            {advance_gen_fn}
            {close_channel_fn}
            {send_for_session_fn}
            {send_mcp_fn}
        """,
        "esp_system.h": r"""
            #pragma once
            #include <cstdlib>
            [[noreturn]] inline void esp_system_abort(const char*) { std::abort(); }
        """,
        "esp_err.h": r"""
            #pragma once
            using esp_err_t = int;
            constexpr esp_err_t ESP_OK = 0, ESP_ERR_INVALID_ARG = 1, ESP_ERR_NVS_NOT_FOUND = 2;
        """,
        "esp_log.h": r"""
            #pragma once
            #include <cstdio>
            #define ESP_LOGE(...) ((void)0)
            #define ESP_LOGW(...) ((void)0)
            #define ESP_LOGI(...) ((void)0)
            #define ESP_LOGD(...) ((void)0)
        """,
        "esp_heap_caps.h": r"""
            #pragma once
            #include <cstddef>
            #include <cstdint>
            #define MALLOC_CAP_INTERNAL (1u << 0)
            #define MALLOC_CAP_8BIT (1u << 1)
            inline size_t heap_caps_get_largest_free_block(uint32_t caps) {
                if ((caps & MALLOC_CAP_INTERNAL) == 0 || (caps & MALLOC_CAP_8BIT) == 0) {
                    std::abort();
                }
                return GetHeapMock().largest_free_block.load(std::memory_order_acquire);
            }
            inline size_t heap_caps_get_free_size(uint32_t caps) {
                if ((caps & MALLOC_CAP_INTERNAL) == 0 || (caps & MALLOC_CAP_8BIT) == 0) {
                    std::abort();
                }
                return GetHeapMock().free_internal.load(std::memory_order_acquire);
            }
            inline void* heap_caps_malloc(size_t n, uint32_t) { return std::malloc(n); }
            inline void heap_caps_free(void* p) { std::free(p); }
        """,
        "freertos/FreeRTOS.h": r"""
            #pragma once
            #include <cstdint>
            using BaseType_t = int;
            using UBaseType_t = unsigned int;
            using TaskHandle_t = void*;
            using TaskFunction_t = void (*)(void*);
            constexpr BaseType_t pdPASS = 1;
            constexpr BaseType_t errCOULD_NOT_ALLOCATE_REQUIRED_MEMORY = -1;
        """,
        "freertos/task.h": r"""
            #pragma once
            #include "freertos/FreeRTOS.h"
            #include <condition_variable>
            #include <mutex>
            #include <thread>
            #include <vector>

            struct TaskRuntime {
                std::mutex mu;
                std::condition_variable cv;
                std::vector<std::thread> threads;
                int create_calls = 0;
                int active_threads = 0;
                int max_active_threads = 0;
                bool fail_next_create = false;
                uint32_t last_stack_size = 0;
                UBaseType_t last_priority = 0;

                static TaskRuntime& GetInstance() {
                    static TaskRuntime rt;
                    return rt;
                }

                void WaitForZeroActiveAndJoin() {
                    std::vector<std::thread> to_join;
                    {
                        std::unique_lock<std::mutex> lock(mu);
                        cv.wait(lock, [&]() { return active_threads == 0; });
                        to_join.swap(threads);
                    }
                    for (auto& t : to_join) {
                        if (t.joinable()) {
                            t.join();
                        }
                    }
                }
            };

            inline BaseType_t xTaskCreate(TaskFunction_t fn, const char*, uint32_t stack_size,
                                          void* arg, UBaseType_t priority, TaskHandle_t*) {
                auto& rt = TaskRuntime::GetInstance();
                std::lock_guard<std::mutex> lock(rt.mu);
                ++rt.create_calls;
                rt.last_stack_size = stack_size;
                rt.last_priority = priority;
                if (rt.fail_next_create) {
                    rt.fail_next_create = false;
                    return errCOULD_NOT_ALLOCATE_REQUIRED_MEMORY;
                }
                ++rt.active_threads;
                if (rt.active_threads > rt.max_active_threads) {
                    rt.max_active_threads = rt.active_threads;
                }
                rt.threads.emplace_back([fn, arg, &rt]() {
                    fn(arg);
                    {
                        std::lock_guard<std::mutex> done_lock(rt.mu);
                        --rt.active_threads;
                    }
                    rt.cv.notify_all();
                });
                return pdPASS;
            }

            inline void vTaskDelete(TaskHandle_t) {}
        """,
        "nvs.h": r"""
            #pragma once
            #include "esp_err.h"
            using nvs_handle_t = unsigned;
            constexpr int NVS_READONLY = 0, NVS_READWRITE = 1;
            inline int nvs_open(const char*, int, nvs_handle_t*) { return ESP_ERR_NVS_NOT_FOUND; }
            inline int nvs_get_str(nvs_handle_t, const char*, char*, size_t*) {
                return ESP_ERR_NVS_NOT_FOUND;
            }
            inline void nvs_close(nvs_handle_t) {}
            inline int nvs_set_str(nvs_handle_t, const char*, const char*) { return ESP_OK; }
            inline int nvs_erase_key(nvs_handle_t, const char*) { return ESP_OK; }
            inline int nvs_commit(nvs_handle_t) { return ESP_OK; }
        """,
        "esp_app_desc.h": r"""
            #pragma once
            struct esp_app_desc_t { const char* version; };
            inline const esp_app_desc_t* esp_app_get_description() {
                static esp_app_desc_t desc{"host-async-test"};
                return &desc;
            }
        """,
        "display.h": r"""
            #pragma once
            struct Display {
                void* GetTheme() { return nullptr; }
                void SetTheme(void*) {}
                bool SupportsGuiOperations() const { return false; }
                int width() const { return 320; }
                int height() const { return 240; }
                bool IsMonochrome() const { return false; }
            };
        """,
        "lvgl_image.h": "",
        "lvgl_theme.h": r"""
            #pragma once
            #include <string>
            class LvglThemeManager {
            public:
                static LvglThemeManager& GetInstance() {
                    static LvglThemeManager m;
                    return m;
                }
                void* GetTheme(const std::string&) { return nullptr; }
            };
        """,
        "board.h": r"""
            #pragma once
            #include <atomic>
            #include <cstdint>
            #include <cstdlib>
            #include <expected>
            #include <memory>
            #include <string>
            #include <thread>
            #include "camera.h"
            #include "display.h"

            struct AudioCodec {
                void SetOutputVolume(int) {}
            };
            struct Backlight {
                void SetBrightness(uint8_t, bool) {}
            };
            struct NetworkError {
                std::string ToString() const { return "stub"; }
            };
            template <typename T>
            using NetworkResult = std::expected<T, NetworkError>;
            class Http {
            public:
                void SetTimeout(int) {}
                void SetHeader(const std::string&, const std::string&) {}
                void SetContent(std::string) {}
                NetworkResult<void> Open(const std::string&, const std::string&) { return {}; }
                NetworkResult<int> Read(char*, size_t) { return 0; }
                NetworkResult<int> GetStatusCode() { return 200; }
                void Close() {}
            };
            class NetworkInterface {
            public:
                std::unique_ptr<Http> CreateHttp(int) { return std::make_unique<Http>(); }
            };
            struct HostCamera : Camera {
                bool bg_capture = false;
                std::atomic<int> capture_count{0};
                std::atomic<bool> last_capture_off_main{false};
                std::string legacy_url = "https://legacy.example/explain";
                std::string legacy_token = "tok";

                void SetExplainUrl(const std::string& url, const std::string& token) override {
                    legacy_url = url;
                    legacy_token = token;
                }
                bool Capture() override {
                    capture_count.fetch_add(1, std::memory_order_acq_rel);
                    last_capture_off_main.store(
                        std::this_thread::get_id() != Application::GetInstance().main_thread_id,
                        std::memory_order_release);
                    return true;
                }
                bool SetHMirror(bool) override { return true; }
                bool SetVFlip(bool) override { return true; }
                bool SupportsBackgroundCapture() const override { return bg_capture; }
                std::expected<std::string, std::string> Explain(
                    const std::string& question) override {
                    return Explain(question, legacy_url, legacy_token);
                }
                std::expected<std::string, std::string> Explain(
                    const std::string& question, const std::string& url,
                    const std::string& token) override {
                    return url + "|" + token + "|" + question;
                }
            };
            class Board {
            public:
                static Board& GetInstance() {
                    static Board board;
                    return board;
                }
                std::string GetDeviceStatusJson() { return "{}"; }
                std::string GetSystemInfoJson() { return "{}"; }
                AudioCodec* GetAudioCodec() {
                    static AudioCodec codec;
                    return &codec;
                }
                Backlight* GetBacklight() { return nullptr; }
                Display* GetDisplay() {
                    static Display display;
                    return &display;
                }
                NetworkInterface* GetNetwork() {
                    static NetworkInterface network;
                    return &network;
                }
                HostCamera* GetCamera() {
                    static HostCamera camera;
                    return &camera;
                }
            };
        """,
    }
    for name, content in stubs.items():
        path = build / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")


DRIVER_CC = r"""
#include "mcp_server.h"
#include "mcp_tools.h"
#include "board.h"
#include <freertos/task.h>

#include <atomic>
#include <cassert>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

static_assert(requires(Application& a, const std::string& s) {
    a.SendMcpMessageForSession(s, 0);
});

namespace {

struct Latch {
    std::mutex mu;
    std::condition_variable cv;
    bool entered = false;
    bool released = false;

    void Reset() {
        std::lock_guard<std::mutex> lock(mu);
        entered = false;
        released = false;
    }
    void EnterAndWait() {
        std::unique_lock<std::mutex> lock(mu);
        entered = true;
        cv.notify_all();
        cv.wait(lock, [&]() { return released; });
    }
    void WaitEntered() {
        std::unique_lock<std::mutex> lock(mu);
        cv.wait(lock, [&]() { return entered; });
    }
    void Release() {
        {
            std::lock_guard<std::mutex> lock(mu);
            released = true;
        }
        cv.notify_all();
    }
};

cJSON* ParseJsonOrAbort(const std::string& raw) {
    cJSON* root = cJSON_Parse(raw.c_str());
    assert(root != nullptr);
    return root;
}

std::string MakeLegacyCall(const std::string& id_json, const std::string& name,
                           const std::string& args_json = "{}") {
    return std::string(R"({"jsonrpc":"2.0","id":)") + id_json +
           R"(,"method":"tools/call","params":{"name":")" + name +
           R"(","arguments":)" + args_json + "}}";
}

std::string MakeModernCall(const std::string& id_json, const std::string& name,
                           const std::string& args_json = "{}",
                           const std::string& extensions_json = "") {
    std::string caps = extensions_json.empty()
                           ? "{}"
                           : std::string(R"({"extensions":)") + extensions_json + "}";
    return std::string(R"({"jsonrpc":"2.0","id":)") + id_json +
           R"(,"method":"tools/call","params":{"name":")" + name +
           R"(","arguments":)" + args_json +
           R"(,"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28",)"
           R"("io.modelcontextprotocol/clientCapabilities":)" +
           caps + "}}}";
}

std::string GetResultText(const std::string& raw) {
    CJsonUniquePtr root(ParseJsonOrAbort(raw));
    auto* result = cJSON_GetObjectItemCaseSensitive(root.get(), "result");
    assert(cJSON_IsObject(result));
    auto* content = cJSON_GetObjectItemCaseSensitive(result, "content");
    assert(cJSON_IsArray(content));
    auto* item = cJSON_GetArrayItem(content, 0);
    auto* text = cJSON_GetObjectItemCaseSensitive(item, "text");
    assert(cJSON_IsString(text));
    return text->valuestring;
}

bool GetResultIsError(const std::string& raw) {
    CJsonUniquePtr root(ParseJsonOrAbort(raw));
    auto* result = cJSON_GetObjectItemCaseSensitive(root.get(), "result");
    assert(cJSON_IsObject(result));
    auto* is_err = cJSON_GetObjectItemCaseSensitive(result, "isError");
    assert(cJSON_IsBool(is_err));
    return cJSON_IsTrue(is_err);
}

int GetErrorCode(const std::string& raw, std::string* message_out = nullptr) {
    CJsonUniquePtr root(ParseJsonOrAbort(raw));
    auto* err = cJSON_GetObjectItemCaseSensitive(root.get(), "error");
    assert(cJSON_IsObject(err));
    auto* code = cJSON_GetObjectItemCaseSensitive(err, "code");
    auto* msg = cJSON_GetObjectItemCaseSensitive(err, "message");
    assert(cJSON_IsNumber(code));
    assert(cJSON_IsString(msg));
    if (message_out) {
        *message_out = msg->valuestring;
    }
    return code->valueint;
}

std::string GetIdRepr(const std::string& raw) {
    CJsonUniquePtr root(ParseJsonOrAbort(raw));
    auto* id = cJSON_GetObjectItemCaseSensitive(root.get(), "id");
    assert(id != nullptr);
    if (cJSON_IsNumber(id)) {
        return std::to_string(static_cast<int64_t>(id->valuedouble));
    }
    CJsonStringUniquePtr printed(cJSON_PrintUnformatted(id));
    assert(printed != nullptr);
    return printed.get();
}

void WaitWorkerIdle() {
    auto& app = Application::GetInstance();
    auto& server = McpServer::GetInstance();
    auto& rt = TaskRuntime::GetInstance();
    assert(app.WaitAndDrainUntil([&]() { return !server.HasAsyncToolInFlight(); }));
    rt.WaitForZeroActiveAndJoin();
    app.DrainAll();
    assert(!server.HasAsyncToolInFlight());
}

void AddAsyncTool(McpServer& server, const std::string& name, const PropertyList& props,
                  ToolCallback cb) {
    auto tool = std::make_unique<McpTool>(name, "test async tool", props, std::move(cb));
    tool->set_async(true);
    server.AddTool(std::move(tool));
}

}  // namespace

int main() {
    auto& app = Application::GetInstance();
    auto& server = McpServer::GetInstance();
    auto& rt = TaskRuntime::GetInstance();
    auto& heap = GetHeapMock();
    auto& replies = app.protocol_->sent_payloads;
    const auto main_tid = app.main_thread_id;

    // -----------------------------------------------------------------------
    // 1. Sync tool never creates worker; async tool runs off main thread and
    //    leaves main loop responsive while blocked on a latch.
    // -----------------------------------------------------------------------
    std::atomic<bool> sync_ran_on_main{false};
    server.AddTool("sync.ping", "sync ping", PropertyList(),
                   [main_tid, &sync_ran_on_main](const PropertyList&) -> ToolResult {
                       sync_ran_on_main.store(std::this_thread::get_id() == main_tid,
                                              std::memory_order_release);
                       return std::string("pong");
                   });

    Latch latch;
    std::atomic<bool> async_ran_off_main{false};
    AddAsyncTool(server, "async.latch",
                 PropertyList({Property("tag", kPropertyTypeString)}),
                 [main_tid, &latch, &async_ran_off_main](const PropertyList& args) -> ToolResult {
                     async_ran_off_main.store(std::this_thread::get_id() != main_tid,
                                              std::memory_order_release);
                     latch.EnterAndWait();
                     return std::string("done:") + args["tag"].value<std::string>();
                 });

    server.ParseMessage(MakeLegacyCall("1", "sync.ping"));
    app.DrainAll();
    assert(rt.create_calls == 0);
    assert(sync_ran_on_main.load(std::memory_order_acquire));
    assert(!server.HasAsyncToolInFlight());
    assert(replies.size() == 1);
    assert(GetResultText(replies[0]) == "pong");
    replies.clear();

    // Launch blocked async tool.
    server.ParseMessage(MakeLegacyCall("2", "async.latch", R"({"tag":"first"})"));
    app.DrainAll();
    assert(rt.create_calls == 1);
    assert(rt.last_stack_size == 8192);
    assert(rt.last_priority == 1);
    assert(server.HasAsyncToolInFlight());
    latch.WaitEntered();
    assert(async_ran_off_main.load(std::memory_order_acquire));

    // While async.latch is blocked, main loop MUST process new events & sync tools immediately.
    bool main_event_processed = false;
    app.Schedule([&]() { main_event_processed = true; });
    server.ParseMessage(MakeLegacyCall("3", "sync.ping"));
    app.DrainAll();
    assert(main_event_processed);
    assert(replies.size() == 1);
    assert(GetIdRepr(replies[0]) == "3");
    assert(GetResultText(replies[0]) == "pong");
    assert(rt.create_calls == 1);

    latch.Release();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 2; }));
    assert(GetIdRepr(replies[1]) == "2");
    assert(GetResultText(replies[1]) == "done:first");
    WaitWorkerIdle();
    replies.clear();

    // -----------------------------------------------------------------------
    // 2. ID correlation, string & safe-int IDs, modern/legacy, tool errors,
    //    large payload move path.
    // -----------------------------------------------------------------------
    AddAsyncTool(server, "async.echo_or_err",
                 PropertyList({Property("text", kPropertyTypeString),
                               Property("fail", kPropertyTypeBoolean, false)}),
                 [](const PropertyList& args) -> ToolResult {
                     if (args["fail"].value<bool>()) {
                         return std::unexpected(args["text"].value<std::string>());
                     }
                     return args["text"].value<std::string>();
                 });

    const std::string big_text(12000, 'Z');
    server.ParseMessage(MakeLegacyCall("101", "async.echo_or_err",
                                       R"({"text":")" + big_text + R"("})"));
    server.ParseMessage(MakeModernCall(R"("str-\"id\"-2")", "async.echo_or_err",
                                       R"({"text":"modern-ok"})"));
    server.ParseMessage(MakeLegacyCall("9007199254740991", "async.echo_or_err",
                                       R"({"text":"legacy boom","fail":true})"));
    app.DrainAll();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 3; }));
    WaitWorkerIdle();

    assert(GetIdRepr(replies[0]) == "101");
    assert(GetResultText(replies[0]) == big_text);
    assert(!GetResultIsError(replies[0]));

    assert(GetIdRepr(replies[1]) == R"("str-\"id\"-2")");
    assert(GetResultText(replies[1]) == "modern-ok");
    assert(!GetResultIsError(replies[1]));
    {
        CJsonUniquePtr root(ParseJsonOrAbort(replies[1]));
        auto* res = cJSON_GetObjectItemCaseSensitive(root.get(), "result");
        auto* rt_field = cJSON_GetObjectItemCaseSensitive(res, "resultType");
        assert(cJSON_IsString(rt_field) && std::string(rt_field->valuestring) == "complete");
    }

    assert(GetIdRepr(replies[2]) == "9007199254740991");
    {
        std::string msg;
        assert(GetErrorCode(replies[2], &msg) == -32603);
        assert(msg == "legacy boom");
    }
    replies.clear();

    // Modern tool error format.
    server.ParseMessage(MakeModernCall(R"("modern-err")", "async.echo_or_err",
                                       R"({"text":"modern boom","fail":true})"));
    app.DrainAll();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 1; }));
    WaitWorkerIdle();
    assert(GetIdRepr(replies[0]) == R"("modern-err")");
    assert(GetResultIsError(replies[0]));
    assert(GetResultText(replies[0]) == "modern boom");
    replies.clear();

    // -----------------------------------------------------------------------
    // 3. Bounded queue: 1 in-flight + 2 waiting; 4th gets busy (legacy & modern);
    //    serial execution with zero overlap.
    // -----------------------------------------------------------------------
    Latch gate;
    std::mutex order_mu;
    std::vector<int> exec_order;
    std::atomic<int> in_tool_now{0};
    std::atomic<int> max_in_tool{0};

    AddAsyncTool(
        server, "async.serial",
        PropertyList({Property("seq", kPropertyTypeInteger),
                      Property("block", kPropertyTypeBoolean, false)}),
        [&](const PropertyList& args) -> ToolResult {
            int cur = in_tool_now.fetch_add(1, std::memory_order_acq_rel) + 1;
            int prev_max = max_in_tool.load(std::memory_order_acquire);
            while (cur > prev_max &&
                   !max_in_tool.compare_exchange_weak(prev_max, cur, std::memory_order_acq_rel)) {
            }
            if (args["block"].value<bool>()) {
                gate.EnterAndWait();
            }
            {
                std::lock_guard<std::mutex> lock(order_mu);
                exec_order.push_back(args["seq"].value<int>());
            }
            in_tool_now.fetch_sub(1, std::memory_order_acq_rel);
            return args["seq"].value<int>();
        });

    server.ParseMessage(MakeLegacyCall("201", "async.serial", R"({"seq":1,"block":true})"));
    app.DrainAll();
    gate.WaitEntered();

    server.ParseMessage(MakeLegacyCall("202", "async.serial", R"({"seq":2})"));
    server.ParseMessage(MakeLegacyCall("203", "async.serial", R"({"seq":3})"));
    server.ParseMessage(MakeLegacyCall("204", "async.serial", R"({"seq":4})"));
    server.ParseMessage(MakeModernCall(R"("busy-modern")", "async.serial", R"({"seq":5})"));
    app.DrainAll();

    assert(replies.size() == 2);
    {
        assert(GetIdRepr(replies[0]) == "204");
        std::string busy_msg;
        assert(GetErrorCode(replies[0], &busy_msg) == -32603);
        assert(busy_msg.find("busy") != std::string::npos);

        assert(GetIdRepr(replies[1]) == R"("busy-modern")");
        assert(GetResultIsError(replies[1]));
        assert(GetResultText(replies[1]).find("busy") != std::string::npos);
    }
    replies.clear();

    gate.Release();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 3; }));
    WaitWorkerIdle();
    assert((exec_order == std::vector<int>{1, 2, 3}));
    assert(max_in_tool.load(std::memory_order_acquire) == 1);
    assert(GetIdRepr(replies[0]) == "201" && GetResultText(replies[0]) == "1");
    assert(GetIdRepr(replies[1]) == "202" && GetResultText(replies[1]) == "2");
    assert(GetIdRepr(replies[2]) == "203" && GetResultText(replies[2]) == "3");
    replies.clear();

    // -----------------------------------------------------------------------
    // 3b. B2 deterministic regression test: execution slot MUST be released
    //     BEFORE the result becomes visible to the main loop, even if the
    //     worker is preempted immediately after Schedule().
    // -----------------------------------------------------------------------
    gate.Reset();
    exec_order.clear();
    Latch after_schedule_latch;

    // Fill all 3 slots: #1 executing (blocked on gate), #2 and #3 waiting.
    server.ParseMessage(MakeLegacyCall("251", "async.serial", R"({"seq":1,"block":true})"));
    app.DrainAll();
    gate.WaitEntered();
    server.ParseMessage(MakeLegacyCall("252", "async.serial", R"({"seq":2})"));
    server.ParseMessage(MakeLegacyCall("253", "async.serial", R"({"seq":3})"));
    app.DrainAll();

    // Pause the worker thread right AFTER it pushes #1's completion closure via Schedule(),
    // before it can loop back to the top of AsyncWorkerLoop().
    {
        std::lock_guard<std::mutex> lock(app.schedule_mu);
        app.after_schedule_hook = [main_tid, &after_schedule_latch]() {
            if (std::this_thread::get_id() != main_tid) {
                after_schedule_latch.EnterAndWait();
            }
        };
    }

    gate.Release();
    after_schedule_latch.WaitEntered();
    // #1's result is now visible on the main loop while worker is frozen right after Schedule().
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 1; }));
    assert(GetIdRepr(replies[0]) == "251");
    assert(GetResultText(replies[0]) == "1");
    replies.clear();

    // Immediately dispatch #4 (slot freed by #1 -> MUST be accepted, NOT busy!)
    // and #5 (3 unfinished: #2, #3, #4 -> MUST still get busy!).
    server.ParseMessage(MakeLegacyCall("254", "async.serial", R"({"seq":4})"));
    server.ParseMessage(MakeLegacyCall("255", "async.serial", R"({"seq":5})"));
    app.DrainAll();
    assert(replies.size() == 1);
    assert(GetIdRepr(replies[0]) == "255");
    {
        std::string busy_msg;
        assert(GetErrorCode(replies[0], &busy_msg) == -32603);
        assert(busy_msg.find("busy") != std::string::npos);
    }
    replies.clear();

    // Clear hook and release worker -> #2, #3, #4 finish cleanly in order.
    {
        std::lock_guard<std::mutex> lock(app.schedule_mu);
        app.after_schedule_hook = nullptr;
    }
    after_schedule_latch.Release();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 3; }));
    WaitWorkerIdle();
    assert((exec_order == std::vector<int>{1, 2, 3, 4}));
    assert(GetIdRepr(replies[0]) == "252" && GetResultText(replies[0]) == "2");
    assert(GetIdRepr(replies[1]) == "253" && GetResultText(replies[1]) == "3");
    assert(GetIdRepr(replies[2]) == "254" && GetResultText(replies[2]) == "4");
    replies.clear();

    // -----------------------------------------------------------------------
    // 4. Stress loop: enqueue right around worker exit — zero lost requests,
    //    zero false busy, zero overlapping workers, all replies on main thread.
    // -----------------------------------------------------------------------
    std::atomic<int> stress_overlap_cur{0};
    std::atomic<int> stress_overlap_max{0};
    AddAsyncTool(server, "async.fast",
                 PropertyList({Property("n", kPropertyTypeInteger)}),
                 [&](const PropertyList& args) -> ToolResult {
                     int cur = stress_overlap_cur.fetch_add(1, std::memory_order_acq_rel) + 1;
                     int prev = stress_overlap_max.load(std::memory_order_acquire);
                     while (cur > prev && !stress_overlap_max.compare_exchange_weak(
                                              prev, cur, std::memory_order_acq_rel)) {
                     }
                     int n = args["n"].value<int>();
                     if (n % 5 == 0) {
                         std::this_thread::yield();
                     }
                     stress_overlap_cur.fetch_sub(1, std::memory_order_acq_rel);
                     return n * 2;
                 });

    const int creates_before_stress = rt.create_calls;
    constexpr int kStressCount = 240;
    for (int i = 0; i < kStressCount; ++i) {
        server.ParseMessage(MakeLegacyCall(std::to_string(1000 + i), "async.fast",
                                           std::string(R"({"n":)") + std::to_string(i) + "}"));
        app.DrainPending();
        if (i % 3 == 0) {
            std::this_thread::sleep_for(std::chrono::microseconds(50));
        }
        // Maintain at most 3 unfinished requests: once i-2 replies are visible, at most 2
        // remain unfinished, so the next enqueue must NEVER be rejected as busy.
        assert(app.WaitAndDrainUntil(
            [&]() { return static_cast<int>(replies.size()) >= i - 1; }));
    }
    assert(app.WaitAndDrainUntil(
        [&]() { return static_cast<int>(replies.size()) == kStressCount; }));
    WaitWorkerIdle();
    assert(rt.create_calls > creates_before_stress);
    assert(stress_overlap_max.load(std::memory_order_acquire) == 1);
    for (int i = 0; i < kStressCount; ++i) {
        assert(GetIdRepr(replies[i]) == std::to_string(1000 + i));
        assert(GetResultText(replies[i]) == std::to_string(i * 2));
    }
    replies.clear();

    // -----------------------------------------------------------------------
    // 5. S4 Heap boundaries (including 512 B TCB/header overhead) & xTaskCreate
    //    failure fallback to sync on main loop, preserving FIFO order.
    // -----------------------------------------------------------------------
    std::atomic<int> sync_fallback_on_main{0};
    AddAsyncTool(server, "async.check_thread", PropertyList(),
                 [main_tid, &sync_fallback_on_main](const PropertyList&) -> ToolResult {
                     if (std::this_thread::get_id() == main_tid) {
                         sync_fallback_on_main.fetch_add(1, std::memory_order_acq_rel);
                         return std::string("main");
                     }
                     return std::string("worker");
                 });

    constexpr size_t kStack = 8192;
    constexpr size_t kOverhead = 512;
    constexpr size_t kReserve = 16 * 1024;
    const int creates_before_fallback = rt.create_calls;

    // 5a: Exact old stack-only boundary (8192) and 1 byte below new boundary (8703) MUST fall back.
    for (size_t block_size : {kStack, kStack + kOverhead - 1}) {
        heap.largest_free_block.store(block_size, std::memory_order_release);
        heap.free_internal.store(64 * 1024, std::memory_order_release);
        server.ParseMessage(MakeLegacyCall("301", "async.check_thread"));
        app.DrainAll();
        assert(rt.create_calls == creates_before_fallback);
        assert(!server.HasAsyncToolInFlight());
        assert(replies.size() == 1 && GetResultText(replies[0]) == "main");
        replies.clear();
    }

    // 5b: Exact old total-free boundary (24576) and 1 byte below new boundary (25087) MUST fall back.
    for (size_t free_size : {kStack + kReserve, kStack + kOverhead + kReserve - 1}) {
        heap.largest_free_block.store(16 * 1024, std::memory_order_release);
        heap.free_internal.store(free_size, std::memory_order_release);
        server.ParseMessage(MakeLegacyCall("302", "async.check_thread"));
        app.DrainAll();
        assert(rt.create_calls == creates_before_fallback);
        assert(!server.HasAsyncToolInFlight());
        assert(replies.size() == 1 && GetResultText(replies[0]) == "main");
        replies.clear();
    }

    // 5c: Exact new passing boundary (largest=8704, free=25088) MUST spawn worker!
    heap.largest_free_block.store(kStack + kOverhead, std::memory_order_release);
    heap.free_internal.store(kStack + kOverhead + kReserve, std::memory_order_release);
    server.ParseMessage(MakeLegacyCall("3025", "async.check_thread"));
    app.DrainAll();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 1; }));
    WaitWorkerIdle();
    assert(rt.create_calls == creates_before_fallback + 1);
    assert(GetResultText(replies[0]) == "worker");
    replies.clear();

    // 5d: Heap OK, xTaskCreate fails -> rolls back cleanly and runs synchronously.
    heap.largest_free_block.store(64 * 1024, std::memory_order_release);
    heap.free_internal.store(128 * 1024, std::memory_order_release);
    {
        std::lock_guard<std::mutex> lock(rt.mu);
        rt.fail_next_create = true;
    }
    server.ParseMessage(MakeLegacyCall("303", "async.check_thread"));
    app.DrainAll();
    assert(rt.create_calls == creates_before_fallback + 2);
    assert(!server.HasAsyncToolInFlight());
    assert(replies.size() == 1 && GetResultText(replies[0]) == "main");
    assert(sync_fallback_on_main.load(std::memory_order_acquire) == 5);
    replies.clear();

    // Subsequent call after xTaskCreate failure spawns worker normally.
    server.ParseMessage(MakeLegacyCall("304", "async.check_thread"));
    app.DrainAll();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 1; }));
    WaitWorkerIdle();
    assert(GetResultText(replies[0]) == "worker");
    replies.clear();

    // 5e: Low heap while worker is ALREADY running must queue behind #1 (never overtake!).
    gate.Reset();
    exec_order.clear();
    server.ParseMessage(MakeLegacyCall("311", "async.serial", R"({"seq":10,"block":true})"));
    app.DrainAll();
    gate.WaitEntered();

    heap.largest_free_block.store(0, std::memory_order_release);
    heap.free_internal.store(0, std::memory_order_release);
    server.ParseMessage(MakeLegacyCall("312", "async.serial", R"({"seq":20})"));
    app.DrainAll();
    assert(replies.empty());
    gate.Release();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 2; }));
    WaitWorkerIdle();
    assert((exec_order == std::vector<int>{10, 20}));
    assert(GetIdRepr(replies[0]) == "311");
    assert(GetIdRepr(replies[1]) == "312");
    replies.clear();
    heap.largest_free_block.store(64 * 1024, std::memory_order_release);
    heap.free_internal.store(128 * 1024, std::memory_order_release);

    // -----------------------------------------------------------------------
    // 6. B1 Session isolation:
    //    (a) Close without reopen (CloseAudioChannel without callback):
    //        in-flight result discarded, queued request skipped, response_sender exempt.
    //    (b) Silent WebSocket close (protocol_->opened=false, no callback, gen unchanged):
    //        main-loop IsAudioChannelOpened() guard discards in-flight result.
    //    (c) Session reopen (gen 1 -> 2): in-flight discarded, queued skipped.
    //    (d) Zero double-Schedule window: CloseAudioChannel queued right behind
    //        completion closure cannot slip between session check and protocol send.
    //    (e) Generation 0 & response_sender exemptions; RemoveTool safety.
    // -----------------------------------------------------------------------
    std::atomic<int> queued_stale_execs{0};
    AddAsyncTool(server, "async.stale_check", PropertyList(),
                 [&queued_stale_execs](const PropertyList&) -> ToolResult {
                     queued_stale_execs.fetch_add(1, std::memory_order_acq_rel);
                     return std::string("should-not-run");
                 });

    std::vector<std::string> custom_replies;
    McpServer::ResponseSender custom_sender = [main_tid, &custom_replies](const std::string& p) {
        if (std::this_thread::get_id() != main_tid) {
            std::abort();
        }
        custom_replies.push_back(p);
    };

    // 6a: CloseAudioChannel() without reopening (no OnAudioChannelClosed callback).
    app.protocol_->emit_close_callback = false;
    app.OpenTestSession();
    latch.Reset();
    server.ParseMessage(MakeLegacyCall("401", "async.latch", R"({"tag":"closed-no-reopen"})"));
    app.DrainAll();
    latch.WaitEntered();

    server.ParseMessage(MakeLegacyCall("402", "async.stale_check"));
    server.ParseMessage(MakeLegacyCall("403", "async.echo_or_err", R"({"text":"lan-ok"})"),
                        custom_sender);
    app.DrainAll();

    // Hang up without reopening!
    app.CloseAudioChannel();
    assert(!app.IsAudioChannelOpened());
    latch.Release();

    assert(app.WaitAndDrainUntil([&]() { return custom_replies.size() == 1; }));
    WaitWorkerIdle();
    assert(replies.empty());
    assert(queued_stale_execs.load(std::memory_order_acquire) == 0);
    assert(GetIdRepr(custom_replies[0]) == "403");
    assert(GetResultText(custom_replies[0]) == "lan-ok");
    custom_replies.clear();

    // 6b: Silent WebSocket close (protocol_->opened flipped false without callback or gen bump).
    app.OpenTestSession();
    latch.Reset();
    server.ParseMessage(MakeLegacyCall("411", "async.latch", R"({"tag":"silent-close"})"));
    app.DrainAll();
    latch.WaitEntered();
    app.protocol_->opened = false;  // No callback, generation unchanged!
    latch.Release();
    WaitWorkerIdle();
    assert(replies.empty());

    // 6c: Close + reopen (new session generation).
    app.OpenTestSession();
    latch.Reset();
    server.ParseMessage(MakeLegacyCall("421", "async.latch", R"({"tag":"reopen-stale"})"));
    app.DrainAll();
    latch.WaitEntered();
    server.ParseMessage(MakeLegacyCall("422", "async.stale_check"));
    app.DrainAll();
    app.OpenTestSession();  // New session opened while #421 in-flight & #422 queued.
    latch.Release();
    WaitWorkerIdle();
    assert(replies.empty());
    assert(queued_stale_execs.load(std::memory_order_acquire) == 0);

    // 6d: Zero double-Schedule window:
    //     Order 1: [completion, close] -> completion checks AND sends atomically BEFORE close
    //     (never schedules a 2nd hop after close where opened==false!).
    app.OpenTestSession();
    app.protocol_->assert_open_on_send = true;
    latch.Reset();
    server.ParseMessage(MakeLegacyCall("431", "async.latch", R"({"tag":"atomic-send"})"));
    app.DrainAll();
    latch.WaitEntered();
    latch.Release();
    // Wait until worker has pushed the completion closure, WITHOUT draining it yet.
    assert(app.WaitUntilPending([&]() { return app.pending.size() == 1; }));
    // Enqueue CloseAudioChannel right behind completion closure!
    app.Schedule([&]() { app.CloseAudioChannel(); });
    assert(app.PendingCount() == 2);
    // Drain all: with single-hop SendMcpMessageForSession, completion sends while opened==true,
    // then close runs. With double-Schedule SendMcpMessage, send would run AFTER close -> abort!
    app.DrainAll();
    WaitWorkerIdle();
    assert(replies.size() == 1);
    assert(GetIdRepr(replies[0]) == "431");
    assert(GetResultText(replies[0]) == "done:atomic-send");
    assert(!app.IsAudioChannelOpened());
    replies.clear();

    //     Order 2: [close, completion] -> close runs first, completion discards!
    app.OpenTestSession();
    latch.Reset();
    server.ParseMessage(MakeLegacyCall("432", "async.latch", R"({"tag":"close-before-send"})"));
    app.DrainAll();
    latch.WaitEntered();
    app.Schedule([&]() { app.CloseAudioChannel(); });
    latch.Release();
    assert(app.WaitUntilPending([&]() { return app.pending.size() == 2; }));
    app.DrainAll();
    WaitWorkerIdle();
    assert(replies.empty());
    app.protocol_->assert_open_on_send = false;

    // 6e: Generation 0 (MQTT call while audio channel closed) is NOT discarded when session opens.
    app.protocol_->opened = false;
    latch.Reset();
    server.ParseMessage(MakeLegacyCall("441", "async.latch", R"({"tag":"gen0"})"));
    app.DrainAll();
    latch.WaitEntered();

    app.OpenTestSession();
    latch.Release();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 1; }));
    WaitWorkerIdle();
    assert(GetIdRepr(replies[0]) == "441");
    assert(GetResultText(replies[0]) == "done:gen0");
    replies.clear();

    // RemoveTool while tool is actively executing on worker stays memory-safe.
    app.protocol_->opened = false;
    Latch remove_latch;
    AddAsyncTool(server, "async.removable", PropertyList(),
                 [&remove_latch](const PropertyList&) -> ToolResult {
                     remove_latch.EnterAndWait();
                     return std::string("survived-remove");
                 });
    server.ParseMessage(MakeLegacyCall("451", "async.removable"));
    app.DrainAll();
    remove_latch.WaitEntered();
    server.RemoveTool("async.removable");
    remove_latch.Release();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 1; }));
    WaitWorkerIdle();
    assert(GetIdRepr(replies[0]) == "451");
    assert(GetResultText(replies[0]) == "survived-remove");
    replies.clear();

    server.ParseMessage(MakeLegacyCall("452", "async.removable"));
    app.DrainAll();
    assert(replies.size() == 1);
    assert(GetErrorCode(replies[0]) == -32602);
    replies.clear();

    // -----------------------------------------------------------------------
    // 7. Real mcp_tools.cc take_photo: sync when SupportsBackgroundCapture()
    //    is false, async when true.
    // -----------------------------------------------------------------------
    auto* camera = Board::GetInstance().GetCamera();
    camera->bg_capture = false;
    server.AddCommonTools();
    const int creates_before_sync_photo = rt.create_calls;
    server.ParseMessage(MakeLegacyCall("501", "self.camera.take_photo", R"({"question":"q1"})"));
    app.DrainAll();
    assert(rt.create_calls == creates_before_sync_photo);
    assert(!camera->last_capture_off_main.load(std::memory_order_acquire));
    assert(replies.size() == 1);
    assert(GetResultText(replies[0]) == "https://legacy.example/explain|tok|q1");
    replies.clear();

    server.RemoveTool("self.camera.take_photo");
    camera->bg_capture = true;
    server.AddCommonTools();
    const int creates_before_async_photo = rt.create_calls;
    server.ParseMessage(MakeModernCall(
        R"("photo-async")", "self.camera.take_photo", R"({"question":"q2"})",
        R"({"me.xiaozhi/vision":{"url":"https://v.example/x","token":"vt"}})"));
    app.DrainAll();
    assert(app.WaitAndDrainUntil([&]() { return replies.size() == 1; }));
    WaitWorkerIdle();
    assert(rt.create_calls == creates_before_async_photo + 1);
    assert(camera->last_capture_off_main.load(std::memory_order_acquire));
    assert(GetIdRepr(replies[0]) == R"("photo-async")");
    assert(GetResultText(replies[0]) == "https://v.example/x|vt|q2");
    replies.clear();

    return 0;
}
"""


class McpAsyncDispatchTests(unittest.TestCase):
    def _compile_and_run_mcp(self, sanitizer_flags):
        compiler = find_compiler()
        if compiler is None:
            self.fail("requires a host C++23 compiler (g++ or c++)")

        cjson_flags = shlex.split(os.environ.get("MCP_CJSON_CFLAGS", "-I/usr/include/cjson"))
        libs = shlex.split(os.environ.get("MCP_CJSON_LIBS", "-lcjson -lmbedcrypto"))
        if (
            "MCP_CJSON_CFLAGS" not in os.environ
            and not Path("/usr/include/mbedtls/base64.h").exists()
            and Path("/usr/include/mbedtls3/mbedtls/base64.h").exists()
        ):
            cjson_flags.append("-I/usr/include/mbedtls3")
            if "MCP_CJSON_LIBS" not in os.environ and Path("/usr/lib/mbedtls3").exists():
                libs = [
                    "-lcjson",
                    "-L/usr/lib/mbedtls3",
                    "-Wl,-rpath,/usr/lib/mbedtls3",
                    "-lmbedcrypto",
                ]

        app_cc = (ROOT / "main/application.cc").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            # Skip only when the libraries are absent; real build errors still fail.
            probe = subprocess.run(
                [*compiler, "-std=c++23", *cjson_flags, "-x", "c++", "-", *libs,
                 "-o", str(build / "probe")],
                input="#include <cJSON.h>\n#include <mbedtls/base64.h>\n"
                      "int main() { cJSON_Delete(cJSON_CreateObject()); size_t n; "
                      "return mbedtls_base64_encode(nullptr, 0, &n, nullptr, 0); }",
                capture_output=True,
                text=True,
            )
            if probe.returncode:
                self.skipTest(
                    "requires cJSON and mbedTLS development files: " + probe.stderr
                )
            write_mcp_stubs(build, app_cc)
            driver = build / "driver.cc"
            driver.write_text(DRIVER_CC, encoding="utf-8")
            exe = build / "mcp_async_test"

            compiled = subprocess.run(
                [
                    *compiler,
                    "-std=c++23",
                    "-fno-exceptions",
                    "-g",
                    "-O1",
                    "-pthread",
                    *sanitizer_flags,
                    *cjson_flags,
                    f"-I{build}",
                    f"-I{ROOT / 'main'}",
                    f"-I{ROOT / 'main/boards/common'}",
                    "-include",
                    str(build / "platform.h"),
                    str(driver),
                    str(build / "app_real_methods.cc"),
                    str(ROOT / "main/mcp_server.cc"),
                    str(ROOT / "main/mcp_tools.cc"),
                    *libs,
                    "-o",
                    str(exe),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)

            env = os.environ.copy()
            env.setdefault("ASAN_OPTIONS", "detect_leaks=1:halt_on_error=1")
            env.setdefault("TSAN_OPTIONS", "halt_on_error=1")
            result = subprocess.run(
                [str(exe)], capture_output=True, text=True, env=env, timeout=45
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _compile_and_run_application_slices(self, sanitizer_flags):
        compiler = find_compiler()
        if compiler is None:
            self.fail("requires a host C++23 compiler (g++ or c++)")

        app_cc = (ROOT / "main/application.cc").read_text(encoding="utf-8")
        advance_gen_fn = extract_block(app_cc, "void Application::AdvanceAudioSessionGeneration()")
        close_channel_fn = extract_block(app_cc, "void Application::CloseAudioChannel()")
        wait_async_fn = extract_block(app_cc, "bool Application::WaitForAsyncToolsIdle(")
        reboot_fn = extract_block(app_cc, "void Application::Reboot()")
        upgrade_fn = extract_block(app_cc, "bool Application::UpgradeFirmware(")
        can_sleep_fn = extract_block(app_cc, "bool Application::CanEnterSleepMode()")
        reset_protocol_fn = extract_block(app_cc, "void Application::ResetProtocol()")
        preconnect_fn = extract_block(app_cc, "void Application::PreconnectAudioChannel()")
        handle_preconnect_fn = extract_block(
            app_cc, "void Application::HandlePreconnectAudioChannel()"
        )
        handle_net_conn_fn = extract_block(
            app_cc, "void Application::HandleNetworkConnectedEvent()"
        )
        handle_net_disc_fn = extract_block(
            app_cc, "void Application::HandleNetworkDisconnectedEvent()"
        )
        on_opened_block = extract_block(
            app_cc, "protocol_->OnAudioChannelOpened([this, codec, &board]()"
        )
        on_opened_body = on_opened_block[on_opened_block.index("{") :]
        on_closed_block = extract_block(
            app_cc, "protocol_->OnAudioChannelClosed([this, &board]()"
        )
        on_closed_body = on_closed_block[on_closed_block.index("{") :]

        code = f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <deque>
#include <functional>
#include <memory>
#include <string>
#include <string_view>

#define TAG "AppSliceTest"
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
#define pdMS_TO_TICKS(ms) (ms)

std::atomic<int64_t> g_now_us{{1'000'000}};
int64_t esp_timer_get_time() {{ return g_now_us.load(std::memory_order_acquire); }}

int g_delay_total_ms = 0;
std::function<void(int)> g_on_delay;
void vTaskDelay(int ms) {{
    g_delay_total_ms += ms;
    g_now_us.fetch_add(static_cast<int64_t>(ms) * 1000, std::memory_order_acq_rel);
    if (g_on_delay) {{
        g_on_delay(ms);
    }}
}}

int g_restart_calls = 0;
void esp_restart() {{ ++g_restart_calls; }}

using TaskHandle_t = void*;
inline int xTaskCreate(void (*)(void*), const char*, unsigned, void*, unsigned, TaskHandle_t*) {{
    return 1;
}}
inline void vTaskDelete(TaskHandle_t) {{}}

enum DeviceState {{
    kDeviceStateUnknown,
    kDeviceStateStarting,
    kDeviceStateWifiConfiguring,
    kDeviceStateIdle,
    kDeviceStateConnecting,
    kDeviceStateListening,
    kDeviceStateSpeaking,
    kDeviceStateNotifying,
    kDeviceStateUpgrading,
    kDeviceStateActivating,
    kDeviceStateAudioTesting,
}};

namespace Lang {{
namespace Strings {{
constexpr const char* OTA_UPGRADE = "OTA";
constexpr const char* UPGRADING = "Upgrading";
constexpr const char* NEW_VERSION = "New ";
constexpr const char* ERROR = "Error";
constexpr const char* UPGRADE_FAILED = "Upgrade failed";
}}
namespace Sounds {{
constexpr std::string_view OGG_UPGRADE = "upg";
constexpr std::string_view OGG_EXCLAMATION = "err";
}}
}}

enum class PowerSaveLevel {{ LOW_POWER, PERFORMANCE }};

struct Display {{
    std::string last_chat;
    void UpdateStatusBar(bool) {{}}
    void SetChatMessage(const char*, const char* msg) {{ last_chat = msg ? msg : ""; }}
}};

struct Board {{
    Display display;
    PowerSaveLevel power_level = PowerSaveLevel::LOW_POWER;
    static Board& GetInstance() {{
        static Board b;
        return b;
    }}
    Display* GetDisplay() {{ return &display; }}
    void SetPowerSaveLevel(PowerSaveLevel lvl) {{ power_level = lvl; }}
    void DismissUiSelector() {{}}
}};

class McpServer {{
public:
    std::atomic<bool> in_flight{{false}};
    static McpServer& GetInstance() {{
        static McpServer s;
        return s;
    }}
    bool HasAsyncToolInFlight() const {{ return in_flight.load(std::memory_order_acquire); }}
}};

struct AudioService {{
    bool idle = true;
    int start_calls = 0;
    int stop_calls = 0;
    bool IsIdle() const {{ return idle; }}
    void Start() {{ ++start_calls; }}
    void Stop() {{ ++stop_calls; }}
}};

struct Ota {{
    static inline int upgrade_calls = 0;
    static inline bool upgrade_result = true;
    static bool Upgrade(const std::string&, std::function<void(int, size_t)>) {{
        ++upgrade_calls;
        return upgrade_result;
    }}
}};

struct Protocol {{
    bool opened = false;
    bool open_succeeds = true;
    int open_calls = 0;
    int close_calls = 0;
    int server_sample_rate() const {{ return 16000; }}
    bool IsAudioChannelOpened() const {{ return opened; }}
    bool OpenAudioChannel() {{
        ++open_calls;
        g_now_us.fetch_add(100'000, std::memory_order_acq_rel);
        opened = open_succeeds;
        return opened;
    }}
    void CloseAudioChannel() {{
        ++close_calls;
        opened = false;
    }}
}};

class Application {{
public:
    static constexpr int64_t kPreconnectCooldownUs = 5 * 1000 * 1000;
    static constexpr int64_t kPreconnectFailureBackoffUs = 60 * 1000 * 1000;
    static constexpr int64_t kPreconnectIdleTimeoutUs = 30 * 1000 * 1000;
    static constexpr int64_t kOtaAsyncToolWaitTimeoutUs = 30 * 1000 * 1000;
    static constexpr int64_t kRebootAsyncToolWaitTimeoutUs = 3 * 1000 * 1000;

    DeviceState state_ = kDeviceStateIdle;
    bool network_connected_ = true;
    bool preconnected_idle_channel_ = false;
    bool pending_listening_start_ = false;
    int64_t preconnect_opened_us_ = 0;
    std::atomic<bool> preconnect_pending_{{false}};
    std::atomic<bool> preconnect_in_progress_{{false}};
    std::atomic<int64_t> preconnect_next_allowed_us_{{0}};
    std::atomic<uint32_t> audio_session_generation_{{0}};
    TaskHandle_t activation_task_handle_ = nullptr;
    AudioService audio_service_;
    std::unique_ptr<Protocol> protocol_ = std::make_unique<Protocol>();
    std::deque<std::function<void()>> scheduled_;
    int alert_calls = 0;
    std::string last_alert_message;

    DeviceState GetDeviceState() const {{ return state_; }}
    bool SetDeviceState(DeviceState s) {{ state_ = s; return true; }}
    uint32_t GetAudioSessionGeneration() const {{
        return audio_session_generation_.load(std::memory_order_acquire);
    }}
    void Alert(const char*, const char* msg, const char*, const std::string_view&) {{
        ++alert_calls;
        last_alert_message = msg ? msg : "";
    }}
    void CancelTts() {{}}
    void ActivationTask() {{}}
    void StopNotification() {{}}
    void Schedule(std::function<void()>&& cb) {{ scheduled_.push_back(std::move(cb)); }}
    void Drain() {{
        while (!scheduled_.empty()) {{
            auto fn = std::move(scheduled_.front());
            scheduled_.pop_front();
            fn();
        }}
    }}
    void TriggerOnAudioChannelOpened() {{
        struct Codec {{ int output_sample_rate() const {{ return 16000; }} }} codec_obj;
        Codec* codec = &codec_obj;
        auto& board = Board::GetInstance();
        {on_opened_body}
    }}
    void TriggerOnAudioChannelClosed() {{
        auto& board = Board::GetInstance();
        {on_closed_body}
    }}

    void AdvanceAudioSessionGeneration();
    void CloseAudioChannel();
    bool WaitForAsyncToolsIdle(int64_t timeout_us);
    void Reboot();
    bool UpgradeFirmware(const std::string& url, const std::string& version = "");
    bool CanEnterSleepMode();
    void ResetProtocol();
    void PreconnectAudioChannel();
    void HandlePreconnectAudioChannel();
    void HandleNetworkConnectedEvent();
    void HandleNetworkDisconnectedEvent();
}};

{advance_gen_fn}
{close_channel_fn}
{wait_async_fn}
{reboot_fn}
{upgrade_fn}
{can_sleep_fn}
{reset_protocol_fn}
{preconnect_fn}
{handle_preconnect_fn}
{handle_net_conn_fn}
{handle_net_disc_fn}

int main() {{
    Application app;
    auto& mcp = McpServer::GetInstance();

    // 1. CanEnterSleepMode() gated by McpServer::HasAsyncToolInFlight().
    mcp.in_flight.store(false, std::memory_order_release);
    assert(app.CanEnterSleepMode());
    mcp.in_flight.store(true, std::memory_order_release);
    assert(!app.CanEnterSleepMode());
    mcp.in_flight.store(false, std::memory_order_release);
    assert(app.CanEnterSleepMode());

    // 1b. OnAudioChannelOpened, OnAudioChannelClosed, CloseAudioChannel, and ResetProtocol
    //     all advance audio_session_generation_ and skip 0 on wrap.
    assert(app.GetAudioSessionGeneration() == 0);
    app.TriggerOnAudioChannelOpened();
    assert(app.GetAudioSessionGeneration() == 1);
    app.TriggerOnAudioChannelClosed();
    assert(app.GetAudioSessionGeneration() == 2);
    app.Drain();
    app.audio_session_generation_.store(UINT32_MAX, std::memory_order_release);
    app.TriggerOnAudioChannelOpened();
    assert(app.GetAudioSessionGeneration() == 1);

    // ResetProtocol invalidates generation even when channel was already silently closed.
    app.protocol_->opened = false;
    const uint32_t gen_before_reset = app.GetAudioSessionGeneration();
    app.ResetProtocol();
    app.Drain();
    assert(app.protocol_ == nullptr);
    assert(app.GetAudioSessionGeneration() != gen_before_reset);
    app.protocol_ = std::make_unique<Protocol>();

    // 2. Preconnect failure backoff: 60s after failure, 5s after success, reset on reconnect.
    app.protocol_->open_succeeds = false;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 1);

    g_now_us.fetch_add(5'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());
    g_now_us.fetch_add(54'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());

    g_now_us.fetch_add(1'000'000, std::memory_order_acq_rel);
    app.protocol_->open_succeeds = true;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 2 && app.protocol_->opened);

    app.protocol_->opened = false;
    g_now_us.fetch_add(4'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());
    g_now_us.fetch_add(1'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 3);

    app.protocol_->opened = false;
    g_now_us.fetch_add(5'000'000, std::memory_order_acq_rel);
    app.protocol_->open_succeeds = false;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 4);

    g_now_us.fetch_add(1'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());

    app.HandleNetworkDisconnectedEvent();
    app.HandleNetworkConnectedEvent();
    app.protocol_->open_succeeds = true;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 5 && app.protocol_->opened);

    // 3. S1: OTA UpgradeFirmware() — zero wait when idle, wait succeeds, timeout aborts safely.
    // 3a. No in-flight async tool -> zero wait in WaitForAsyncToolsIdle().
    mcp.in_flight.store(false, std::memory_order_release);
    g_delay_total_ms = 0;
    assert(app.WaitForAsyncToolsIdle(Application::kOtaAsyncToolWaitTimeoutUs));
    assert(g_delay_total_ms == 0);

    // 3b. In-flight async tool finishes within 30s -> waits 250ms, then upgrades & reboots.
    app.protocol_ = std::make_unique<Protocol>();
    app.protocol_->opened = true;
    app.state_ = kDeviceStateListening;
    Ota::upgrade_calls = 0;
    Ota::upgrade_result = true;
    g_restart_calls = 0;
    g_delay_total_ms = 0;
    app.audio_service_.stop_calls = 0;
    mcp.in_flight.store(true, std::memory_order_release);
    int poll_ms = 0;
    g_on_delay = [&](int ms) {{
        if (mcp.in_flight.load(std::memory_order_acquire)) {{
            poll_ms += ms;
            if (poll_ms >= 250) {{
                mcp.in_flight.store(false, std::memory_order_release);
            }}
        }}
    }};
    assert(app.UpgradeFirmware("https://ota.example/fw.bin", "1.0.0"));
    g_on_delay = nullptr;
    assert(poll_ms == 250);
    assert(Ota::upgrade_calls == 1);
    assert(g_restart_calls == 1);

    // 3c. In-flight async tool exceeds 30s -> aborts upgrade, returns false, audio NOT stopped,
    //     Ota::Upgrade NOT called, device returns to Idle + LOW_POWER with failure alert.
    app.protocol_ = std::make_unique<Protocol>();
    app.protocol_->opened = true;
    app.state_ = kDeviceStateListening;
    Board::GetInstance().power_level = PowerSaveLevel::PERFORMANCE;
    Ota::upgrade_calls = 0;
    g_restart_calls = 0;
    app.audio_service_.stop_calls = 0;
    app.alert_calls = 0;
    g_delay_total_ms = 0;
    mcp.in_flight.store(true, std::memory_order_release);
    assert(!app.UpgradeFirmware("https://ota.example/fw.bin", "1.0.0"));
    assert(Ota::upgrade_calls == 0);
    assert(app.audio_service_.stop_calls == 0);
    assert(g_restart_calls == 0);
    assert(app.GetDeviceState() == kDeviceStateIdle);
    assert(Board::GetInstance().power_level == PowerSaveLevel::LOW_POWER);
    assert(app.alert_calls == 1 && app.last_alert_message == Lang::Strings::UPGRADE_FAILED);
    // 30,000ms wait timeout + 3,000ms failure alert display delay.
    assert(g_delay_total_ms == 33000);

    // 4. S1: Reboot() — zero extra wait when idle, waits up to 3s cap and still restarts on timeout.
    // 4a. Idle -> only existing 1000ms delay.
    mcp.in_flight.store(false, std::memory_order_release);
    g_delay_total_ms = 0;
    g_restart_calls = 0;
    app.Reboot();
    assert(g_restart_calls == 1);
    assert(g_delay_total_ms == 1000);

    // 4b. Finishes at 200ms -> waits 200ms + 1000ms, restarts.
    mcp.in_flight.store(true, std::memory_order_release);
    g_delay_total_ms = 0;
    g_restart_calls = 0;
    int reboot_poll_ms = 0;
    g_on_delay = [&](int ms) {{
        if (mcp.in_flight.load(std::memory_order_acquire)) {{
            reboot_poll_ms += ms;
            if (reboot_poll_ms >= 200) {{
                mcp.in_flight.store(false, std::memory_order_release);
            }}
        }}
    }};
    app.Reboot();
    g_on_delay = nullptr;
    assert(g_restart_calls == 1);
    assert(reboot_poll_ms == 200);
    assert(g_delay_total_ms == 1200);

    // 4c. Stuck > 3s -> caps wait at 3000ms (+ 1000ms existing) and still calls esp_restart().
    mcp.in_flight.store(true, std::memory_order_release);
    g_delay_total_ms = 0;
    g_restart_calls = 0;
    app.Reboot();
    assert(g_restart_calls == 1);
    assert(g_delay_total_ms == 4000);

    return 0;
}}
"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "app_slices.cc"
            exe = Path(tmp) / "app_slices_bin"
            src.write_text(code, encoding="utf-8")
            compiled = subprocess.run(
                [
                    *compiler,
                    "-std=c++23",
                    "-fno-exceptions",
                    "-g",
                    "-O1",
                    "-pthread",
                    *sanitizer_flags,
                    str(src),
                    "-o",
                    str(exe),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
            env = os.environ.copy()
            env.setdefault("ASAN_OPTIONS", "detect_leaks=1:halt_on_error=1")
            env.setdefault("TSAN_OPTIONS", "halt_on_error=1")
            result = subprocess.run(
                [str(exe)], capture_output=True, text=True, env=env, timeout=30
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mcp_async_dispatch_asan_ubsan(self):
        self._compile_and_run_mcp(
            ["-fsanitize=address,undefined", "-fno-sanitize-recover=undefined"]
        )

    def test_mcp_async_dispatch_tsan(self):
        self._compile_and_run_mcp(["-fsanitize=thread"])

    def test_application_sleep_and_preconnect_backoff_asan_ubsan(self):
        self._compile_and_run_application_slices(
            ["-fsanitize=address,undefined", "-fno-sanitize-recover=undefined"]
        )

    def test_application_sleep_and_preconnect_backoff_tsan(self):
        self._compile_and_run_application_slices(["-fsanitize=thread"])


if __name__ == "__main__":
    unittest.main()
