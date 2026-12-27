"""Host C++23 tests for real async MCP tool dispatch, sleep guard, and preconnect backoff.

Compiles real production main/mcp_server.cc and main/mcp_tools.cc (with real std::thread
backing xTaskCreate), plus real main/application.cc slices for CanEnterSleepMode() and
preconnect failure backoff, under BOTH ASan+UBSan and TSan.
"""

import json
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


def write_mcp_stubs(build: Path):
    stubs = {
        "platform.h": r"""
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
            #include <mutex>
            #include <string>
            #include <thread>
            #include <utility>
            #include <vector>

            struct HeapMock {
                std::atomic<size_t> largest_free_block{64 * 1024};
                std::atomic<size_t> free_internal{128 * 1024};
            };
            inline HeapMock& GetHeapMock() {
                static HeapMock mock;
                return mock;
            }

            class Application {
            public:
                std::thread::id main_thread_id = std::this_thread::get_id();
                std::mutex schedule_mu;
                std::condition_variable schedule_cv;
                std::deque<std::function<void()>> pending;
                std::vector<std::string> default_replies;
                std::atomic<bool> audio_channel_opened{false};
                std::atomic<uint32_t> audio_session_generation{0};

                static Application& GetInstance() {
                    static Application app;
                    return app;
                }
                void Schedule(std::function<void()>&& fn) {
                    {
                        std::lock_guard<std::mutex> lock(schedule_mu);
                        pending.push_back(std::move(fn));
                    }
                    schedule_cv.notify_all();
                }
                bool DrainPending() {
                    std::deque<std::function<void()>> tasks;
                    {
                        std::lock_guard<std::mutex> lock(schedule_mu);
                        tasks.swap(pending);
                    }
                    bool ran = !tasks.empty();
                    for (auto& task : tasks) {
                        task();
                    }
                    return ran;
                }
                void DrainAll() {
                    while (DrainPending()) {
                    }
                }
                template <typename Pred>
                bool WaitAndDrainUntil(Pred pred, int timeout_ms = 10000) {
                    auto deadline =
                        std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
                    while (true) {
                        DrainAll();
                        if (pred()) {
                            return true;
                        }
                        std::unique_lock<std::mutex> lock(schedule_mu);
                        if (pending.empty()) {
                            schedule_cv.wait_until(
                                lock, deadline,
                                [&]() { return !pending.empty() || pred(); });
                        }
                        if (pending.empty() && !pred() &&
                            std::chrono::steady_clock::now() >= deadline) {
                            return false;
                        }
                    }
                }
                bool IsAudioChannelOpened() const {
                    return audio_channel_opened.load(std::memory_order_acquire);
                }
                uint32_t GetAudioSessionGeneration() const {
                    return audio_session_generation.load(std::memory_order_acquire);
                }
                void SendMcpMessage(std::string payload) {
                    if (std::this_thread::get_id() != main_thread_id) {
                        std::abort();
                    }
                    default_replies.push_back(std::move(payload));
                }
                void Reboot() { std::abort(); }
                bool UpgradeFirmware(const std::string&) { std::abort(); }
            };

            class TaskPriorityReset {
            public:
                explicit TaskPriorityReset(int) {}
            };

            class Settings {
            public:
                Settings(const std::string&, bool = false) {}
                int GetInt(const std::string&, int fallback) { return fallback; }
                bool GetBool(const std::string&, bool fallback) { return fallback; }
                std::string GetString(const std::string&, const std::string& fallback) {
                    return fallback;
                }
                void SetInt(const std::string&, int) {}
                void SetString(const std::string&, const std::string&) {}
            };

            inline void vTaskDelay(int) { std::abort(); }
            #define pdMS_TO_TICKS(value) (value)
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
    assert(app.default_replies.size() == 1);
    assert(GetResultText(app.default_replies[0]) == "pong");
    app.default_replies.clear();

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
    assert(app.default_replies.size() == 1);
    assert(GetIdRepr(app.default_replies[0]) == "3");
    assert(GetResultText(app.default_replies[0]) == "pong");
    assert(rt.create_calls == 1);  // Sync tool did not spawn a task.

    latch.Release();
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 2; }));
    assert(GetIdRepr(app.default_replies[1]) == "2");
    assert(GetResultText(app.default_replies[1]) == "done:first");
    WaitWorkerIdle();
    app.default_replies.clear();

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
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 3; }));
    WaitWorkerIdle();

    assert(GetIdRepr(app.default_replies[0]) == "101");
    assert(GetResultText(app.default_replies[0]) == big_text);
    assert(!GetResultIsError(app.default_replies[0]));

    assert(GetIdRepr(app.default_replies[1]) == R"("str-\"id\"-2")");
    assert(GetResultText(app.default_replies[1]) == "modern-ok");
    assert(!GetResultIsError(app.default_replies[1]));
    {
        CJsonUniquePtr root(ParseJsonOrAbort(app.default_replies[1]));
        auto* res = cJSON_GetObjectItemCaseSensitive(root.get(), "result");
        auto* rt_field = cJSON_GetObjectItemCaseSensitive(res, "resultType");
        assert(cJSON_IsString(rt_field) && std::string(rt_field->valuestring) == "complete");
    }

    assert(GetIdRepr(app.default_replies[2]) == "9007199254740991");
    {
        std::string msg;
        assert(GetErrorCode(app.default_replies[2], &msg) == -32603);
        assert(msg == "legacy boom");
    }
    app.default_replies.clear();

    // Modern tool error format.
    server.ParseMessage(MakeModernCall(R"("modern-err")", "async.echo_or_err",
                                       R"({"text":"modern boom","fail":true})"));
    app.DrainAll();
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 1; }));
    WaitWorkerIdle();
    assert(GetIdRepr(app.default_replies[0]) == R"("modern-err")");
    assert(GetResultIsError(app.default_replies[0]));
    assert(GetResultText(app.default_replies[0]) == "modern boom");
    app.default_replies.clear();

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

    // Request 1: in-flight (blocked on gate).
    server.ParseMessage(MakeLegacyCall("201", "async.serial", R"({"seq":1,"block":true})"));
    app.DrainAll();
    gate.WaitEntered();

    // Requests 2 & 3: waiting in queue (2 slots).
    server.ParseMessage(MakeLegacyCall("202", "async.serial", R"({"seq":2})"));
    server.ParseMessage(MakeLegacyCall("203", "async.serial", R"({"seq":3})"));
    // Requests 4 (legacy) & 5 (modern): exceed 1 + 2 bound -> busy!
    server.ParseMessage(MakeLegacyCall("204", "async.serial", R"({"seq":4})"));
    server.ParseMessage(MakeModernCall(R"("busy-modern")", "async.serial", R"({"seq":5})"));
    app.DrainAll();

    // Both busy replies arrive immediately on main thread before gate is released!
    assert(app.default_replies.size() == 2);
    {
        assert(GetIdRepr(app.default_replies[0]) == "204");
        std::string busy_msg;
        assert(GetErrorCode(app.default_replies[0], &busy_msg) == -32603);
        assert(busy_msg.find("busy") != std::string::npos);

        assert(GetIdRepr(app.default_replies[1]) == R"("busy-modern")");
        assert(GetResultIsError(app.default_replies[1]));
        assert(GetResultText(app.default_replies[1]).find("busy") != std::string::npos);
    }
    app.default_replies.clear();

    // Release gate -> 1, 2, 3 finish strictly serially in FIFO order.
    gate.Release();
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 3; }));
    WaitWorkerIdle();
    assert((exec_order == std::vector<int>{1, 2, 3}));
    assert(max_in_tool.load(std::memory_order_acquire) == 1);
    assert(GetIdRepr(app.default_replies[0]) == "201" && GetResultText(app.default_replies[0]) == "1");
    assert(GetIdRepr(app.default_replies[1]) == "202" && GetResultText(app.default_replies[1]) == "2");
    assert(GetIdRepr(app.default_replies[2]) == "203" && GetResultText(app.default_replies[2]) == "3");
    app.default_replies.clear();

    // -----------------------------------------------------------------------
    // 4. Stress loop: enqueue right around worker exit — zero lost requests,
    //    zero overlapping workers, all replies on main thread.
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
            // Let the worker finish or race its exit right as the next iteration enqueues.
            std::this_thread::sleep_for(std::chrono::microseconds(50));
        }
        // Keep queue below saturation so every single request must succeed (none busy).
        assert(app.WaitAndDrainUntil(
            [&]() { return static_cast<int>(app.default_replies.size()) >= i - 1; }));
    }
    assert(app.WaitAndDrainUntil(
        [&]() { return static_cast<int>(app.default_replies.size()) == kStressCount; }));
    WaitWorkerIdle();
    assert(rt.create_calls > creates_before_stress);
    assert(stress_overlap_max.load(std::memory_order_acquire) == 1);
    for (int i = 0; i < kStressCount; ++i) {
        assert(GetIdRepr(app.default_replies[i]) == std::to_string(1000 + i));
        assert(GetResultText(app.default_replies[i]) == std::to_string(i * 2));
    }
    app.default_replies.clear();

    // -----------------------------------------------------------------------
    // 5. Heap insufficient & xTaskCreate failure fallback to sync on main loop,
    //    and no overtaking when a worker is already running.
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

    // 5a: Fragmented heap (largest_free_block < 8192 stack).
    const int creates_before_fallback = rt.create_calls;
    heap.largest_free_block.store(4096, std::memory_order_release);
    heap.free_internal.store(64 * 1024, std::memory_order_release);
    server.ParseMessage(MakeLegacyCall("301", "async.check_thread"));
    app.DrainAll();
    assert(rt.create_calls == creates_before_fallback);
    assert(!server.HasAsyncToolInFlight());
    assert(app.default_replies.size() == 1);
    assert(GetResultText(app.default_replies[0]) == "main");

    // 5b: Insufficient total internal reserve (8192 + 16384 = 24576 required, only 20480 free).
    heap.largest_free_block.store(16 * 1024, std::memory_order_release);
    heap.free_internal.store(20 * 1024, std::memory_order_release);
    server.ParseMessage(MakeLegacyCall("302", "async.check_thread"));
    app.DrainAll();
    assert(rt.create_calls == creates_before_fallback);
    assert(!server.HasAsyncToolInFlight());
    assert(app.default_replies.size() == 2);
    assert(GetResultText(app.default_replies[1]) == "main");

    // 5c: Heap OK, but xTaskCreate fails -> rolls back cleanly and runs synchronously.
    heap.largest_free_block.store(64 * 1024, std::memory_order_release);
    heap.free_internal.store(128 * 1024, std::memory_order_release);
    {
        std::lock_guard<std::mutex> lock(rt.mu);
        rt.fail_next_create = true;
    }
    server.ParseMessage(MakeLegacyCall("303", "async.check_thread"));
    app.DrainAll();
    assert(rt.create_calls == creates_before_fallback + 1);
    assert(!server.HasAsyncToolInFlight());
    assert(app.default_replies.size() == 3);
    assert(GetResultText(app.default_replies[2]) == "main");
    assert(sync_fallback_on_main.load(std::memory_order_acquire) == 3);
    app.default_replies.clear();

    // Subsequent call after xTaskCreate failure spawns worker normally.
    server.ParseMessage(MakeLegacyCall("304", "async.check_thread"));
    app.DrainAll();
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 1; }));
    WaitWorkerIdle();
    assert(GetResultText(app.default_replies[0]) == "worker");
    app.default_replies.clear();

    // 5d: Low heap while worker is ALREADY running must queue behind #1 (never overtake!).
    gate.Reset();
    exec_order.clear();
    server.ParseMessage(MakeLegacyCall("311", "async.serial", R"({"seq":10,"block":true})"));
    app.DrainAll();
    gate.WaitEntered();

    heap.largest_free_block.store(0, std::memory_order_release);
    heap.free_internal.store(0, std::memory_order_release);
    server.ParseMessage(MakeLegacyCall("312", "async.serial", R"({"seq":20})"));
    app.DrainAll();
    assert(app.default_replies.empty());  // Must NOT overtake #10 synchronously!
    gate.Release();
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 2; }));
    WaitWorkerIdle();
    assert((exec_order == std::vector<int>{10, 20}));
    assert(GetIdRepr(app.default_replies[0]) == "311");
    assert(GetIdRepr(app.default_replies[1]) == "312");
    app.default_replies.clear();
    heap.largest_free_block.store(64 * 1024, std::memory_order_release);
    heap.free_internal.store(128 * 1024, std::memory_order_release);

    // -----------------------------------------------------------------------
    // 6. Session isolation: changed session discards in-flight result & skips
    //    queued call without executing it; gen 0 & response_sender exempt;
    //    RemoveTool during execution stays safe; response_sender only on main thread.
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

    app.audio_channel_opened.store(true, std::memory_order_release);
    app.audio_session_generation.store(1, std::memory_order_release);
    latch.Reset();

    // Req A: in-flight (session 1, default sender) -> result must be discarded.
    server.ParseMessage(MakeLegacyCall("401", "async.latch", R"({"tag":"stale"})"));
    app.DrainAll();
    latch.WaitEntered();

    // Req B: queued (session 1, default sender) -> must be skipped without executing.
    server.ParseMessage(MakeLegacyCall("402", "async.stale_check"));
    // Req C: queued (custom response_sender) -> exempt from session check!
    server.ParseMessage(MakeLegacyCall("403", "async.echo_or_err", R"({"text":"lan-ok"})"),
                        custom_sender);
    app.DrainAll();

    // User interrupts and starts new session (generation 1 -> 2).
    app.audio_session_generation.store(2, std::memory_order_release);
    latch.Release();

    assert(app.WaitAndDrainUntil([&]() { return custom_replies.size() == 1; }));
    WaitWorkerIdle();
    assert(app.default_replies.empty());
    assert(queued_stale_execs.load(std::memory_order_acquire) == 0);
    assert(GetIdRepr(custom_replies[0]) == "403");
    assert(GetResultText(custom_replies[0]) == "lan-ok");
    custom_replies.clear();

    // Generation 0 (MQTT call while audio channel closed) is NOT discarded when session opens.
    app.audio_channel_opened.store(false, std::memory_order_release);
    latch.Reset();
    server.ParseMessage(MakeLegacyCall("404", "async.latch", R"({"tag":"gen0"})"));
    app.DrainAll();
    latch.WaitEntered();

    app.audio_channel_opened.store(true, std::memory_order_release);
    app.audio_session_generation.store(3, std::memory_order_release);
    latch.Release();
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 1; }));
    WaitWorkerIdle();
    assert(GetIdRepr(app.default_replies[0]) == "404");
    assert(GetResultText(app.default_replies[0]) == "done:gen0");
    app.default_replies.clear();

    // RemoveTool while tool is actively executing on worker stays memory-safe.
    Latch remove_latch;
    AddAsyncTool(server, "async.removable", PropertyList(),
                 [&remove_latch](const PropertyList&) -> ToolResult {
                     remove_latch.EnterAndWait();
                     return std::string("survived-remove");
                 });
    server.ParseMessage(MakeLegacyCall("405", "async.removable"));
    app.DrainAll();
    remove_latch.WaitEntered();
    server.RemoveTool("async.removable");
    remove_latch.Release();
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 1; }));
    WaitWorkerIdle();
    assert(GetIdRepr(app.default_replies[0]) == "405");
    assert(GetResultText(app.default_replies[0]) == "survived-remove");
    app.default_replies.clear();

    // Removed tool is no longer callable.
    server.ParseMessage(MakeLegacyCall("406", "async.removable"));
    app.DrainAll();
    assert(app.default_replies.size() == 1);
    assert(GetErrorCode(app.default_replies[0]) == -32602);
    app.default_replies.clear();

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
    assert(app.default_replies.size() == 1);
    assert(GetResultText(app.default_replies[0]) == "https://legacy.example/explain|tok|q1");
    app.default_replies.clear();

    server.RemoveTool("self.camera.take_photo");
    camera->bg_capture = true;
    server.AddCommonTools();
    const int creates_before_async_photo = rt.create_calls;
    server.ParseMessage(MakeModernCall(
        R"("photo-async")", "self.camera.take_photo", R"({"question":"q2"})",
        R"({"me.xiaozhi/vision":{"url":"https://v.example/x","token":"vt"}})"));
    app.DrainAll();
    assert(app.WaitAndDrainUntil([&]() { return app.default_replies.size() == 1; }));
    WaitWorkerIdle();
    assert(rt.create_calls == creates_before_async_photo + 1);
    assert(camera->last_capture_off_main.load(std::memory_order_acquire));
    assert(GetIdRepr(app.default_replies[0]) == R"("photo-async")");
    assert(GetResultText(app.default_replies[0]) == "https://v.example/x|vt|q2");
    app.default_replies.clear();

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
                libs = ["-lcjson", "-L/usr/lib/mbedtls3", "-Wl,-rpath,/usr/lib/mbedtls3", "-lmbedcrypto"]

        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            write_mcp_stubs(build)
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
        can_sleep_fn = extract_block(app_cc, "bool Application::CanEnterSleepMode()")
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

        code = f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <deque>
#include <functional>
#include <memory>

#define TAG "AppSliceTest"
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)

std::atomic<int64_t> g_now_us{{1'000'000}};
int64_t esp_timer_get_time() {{ return g_now_us.load(std::memory_order_acquire); }}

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

struct Display {{
    void UpdateStatusBar(bool) {{}}
}};
enum class PowerSaveLevel {{ LOW_POWER, PERFORMANCE }};
struct Board {{
    Display display;
    static Board& GetInstance() {{
        static Board b;
        return b;
    }}
    Display* GetDisplay() {{ return &display; }}
    void SetPowerSaveLevel(PowerSaveLevel) {{}}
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
    bool IsIdle() const {{ return idle; }}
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

    DeviceState state_ = kDeviceStateIdle;
    bool network_connected_ = true;
    bool preconnected_idle_channel_ = false;
    int64_t preconnect_opened_us_ = 0;
    std::atomic<bool> preconnect_pending_{{false}};
    std::atomic<bool> preconnect_in_progress_{{false}};
    std::atomic<int64_t> preconnect_next_allowed_us_{{0}};
    std::atomic<uint32_t> audio_session_generation_{{0}};
    TaskHandle_t activation_task_handle_ = nullptr;
    AudioService audio_service_;
    std::unique_ptr<Protocol> protocol_ = std::make_unique<Protocol>();
    std::deque<std::function<void()>> scheduled_;

    DeviceState GetDeviceState() const {{ return state_; }}
    bool SetDeviceState(DeviceState s) {{ state_ = s; return true; }}
    uint32_t GetAudioSessionGeneration() const {{
        return audio_session_generation_.load(std::memory_order_acquire);
    }}
    void TriggerOnAudioChannelOpened() {{
        struct Codec {{ int output_sample_rate() const {{ return 16000; }} }} codec_obj;
        Codec* codec = &codec_obj;
        auto& board = Board::GetInstance();
        {on_opened_body}
    }}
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

    bool CanEnterSleepMode();
    void PreconnectAudioChannel();
    void HandlePreconnectAudioChannel();
    void HandleNetworkConnectedEvent();
    void HandleNetworkDisconnectedEvent();
}};

{can_sleep_fn}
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

    // 1b. OnAudioChannelOpened increments audio_session_generation_ and skips 0 on wrap.
    assert(app.GetAudioSessionGeneration() == 0);
    app.TriggerOnAudioChannelOpened();
    assert(app.GetAudioSessionGeneration() == 1);
    app.TriggerOnAudioChannelOpened();
    assert(app.GetAudioSessionGeneration() == 2);
    app.audio_session_generation_.store(UINT32_MAX, std::memory_order_release);
    app.TriggerOnAudioChannelOpened();
    assert(app.GetAudioSessionGeneration() == 1);

    // 2. Preconnect failure backoff: 60s after failure, 5s after success, reset on reconnect.
    app.protocol_->open_succeeds = false;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 1);

    // Blocked at +5s and +59s after failure.
    g_now_us.fetch_add(5'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());
    g_now_us.fetch_add(54'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());

    // Allowed at +60s; success restores 5s cooldown.
    g_now_us.fetch_add(1'000'000, std::memory_order_acq_rel);
    app.protocol_->open_succeeds = true;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 2);
    assert(app.protocol_->opened);

    // Close and retry at +4s (blocked) then +5s (allowed).
    app.protocol_->opened = false;
    g_now_us.fetch_add(4'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());
    g_now_us.fetch_add(1'000'000, std::memory_order_acq_rel);
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 3);

    // Trigger another failure (60s backoff), then verify HandleNetworkConnectedEvent() clears it.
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
    assert(app.protocol_->open_calls == 5);
    assert(app.protocol_->opened);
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
