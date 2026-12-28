"""Exercise Watcher language code parsing, fallback, and UI language resolution on the host."""

import os
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


class WatcherLanguageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            raise unittest.SkipTest("requires a host C++23 compiler")
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        build = Path(cls.directory.name)

        src = (ROOT / "main/boards/sensecap-watcher/watcher_settings_ui.cc").read_text()
        start = src.index("WatcherLanguageMode WatcherSettingsUi::DefaultLanguageMode()")
        end = src.index("\nWatcherUiLanguage WatcherSettingsUi::GetLanguage()", start)
        helpers = src[start:end]

        harness = textwrap.dedent(r'''
            #include <iostream>
            #include <string>

            enum class WatcherUiLanguage { Zh = 0, En = 1 };
            enum class WatcherLanguageMode { Zh = 0, En = 1, Auto = 2 };

            struct WatcherSettingsUi {
                static WatcherLanguageMode DefaultLanguageMode();
                static WatcherLanguageMode ParseLanguageCode(const std::string& code);
                static const char* LanguageModeToCode(WatcherLanguageMode mode);
                static WatcherUiLanguage ResolveUiLanguage(WatcherLanguageMode mode);
            };
        ''') + helpers + textwrap.dedent(r'''
            int main(int argc, char** argv) {
                std::string input = argc > 1 ? argv[1] : "";
                auto mode = WatcherSettingsUi::ParseLanguageCode(input);
                auto ui = WatcherSettingsUi::ResolveUiLanguage(mode);
                std::cout << WatcherSettingsUi::LanguageModeToCode(mode) << ","
                          << (ui == WatcherUiLanguage::Zh ? "zh" : "en") << "\n";
                return 0;
            }
        ''')
        (build / "watcher_lang.cc").write_text(harness)

        cls.binaries = {}
        for label, defines in [
            ("zh_cn", ["-DCONFIG_LANGUAGE_ZH_CN=1"]),
            ("zh_tw", ["-DCONFIG_LANGUAGE_ZH_TW=1"]),
            ("en_us", ["-DCONFIG_LANGUAGE_EN_US=1"]),
        ]:
            binary = build / f"watcher_lang_{label}"
            res = subprocess.run(
                compiler + ["-std=c++23", "-fno-exceptions", *defines,
                            str(build / "watcher_lang.cc"), "-o", str(binary)],
                capture_output=True, text=True,
            )
            if res.returncode:
                raise RuntimeError(f"Watcher language host compile failed ({label}):\n{res.stderr}")
            cls.binaries[label] = binary

    def eval_case(self, build_lang, nvs_value):
        res = subprocess.run(
            [str(self.binaries[build_lang]), nvs_value],
            capture_output=True, text=True, check=True,
        )
        code, ui = res.stdout.strip().split(",")
        return code, ui

    def test_valid_values_preserved(self):
        for build_lang, expected_auto_ui in [("zh_cn", "zh"), ("zh_tw", "zh"), ("en_us", "en")]:
            with self.subTest(build_lang=build_lang):
                self.assertEqual(self.eval_case(build_lang, "zh"), ("zh", "zh"))
                self.assertEqual(self.eval_case(build_lang, "en"), ("en", "en"))
                self.assertEqual(self.eval_case(build_lang, "auto"), ("auto", expected_auto_ui))

    def test_empty_and_invalid_values_fallback_to_compile_default(self):
        for bad in ("", "xx", "ZH", "en-US", "fr", "123"):
            with self.subTest(bad=bad):
                self.assertEqual(self.eval_case("zh_cn", bad), ("zh", "zh"))
                self.assertEqual(self.eval_case("zh_tw", bad), ("zh", "zh"))
                self.assertEqual(self.eval_case("en_us", bad), ("en", "en"))


class WatcherLanguageCloseAndRaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            raise unittest.SkipTest("requires a host C++23 compiler")
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        build = Path(cls.directory.name)

        # 1) Compile real Protocol::ExtractHelloLanguage and ShouldCloseForLanguageChange
        flags = shlex.split(os.environ.get("MCP_CJSON_CFLAGS", "-I/usr/include/cjson"))
        libs = shlex.split(os.environ.get("MCP_CJSON_LIBS", "-lcjson"))
        probe = subprocess.run(
            compiler + ["-std=c++23", *flags, "-x", "c++", "-", *libs, "-o", str(build / "probe")],
            input="#include <cJSON.h>\nint main() { cJSON_Delete(cJSON_CreateObject()); }\n",
            text=True, capture_output=True,
        )
        if probe.returncode:
            raise unittest.SkipTest("requires C++23 and cJSON: " + probe.stderr)

        protocol_src = (ROOT / "main/protocols/protocol.cc").read_text()
        start = protocol_src.index("std::string Protocol::ExtractHelloLanguage(")
        end = protocol_src.index("\nstd::string Protocol::hello_language()", start)
        proto_helpers = protocol_src[start:end]

        proto_harness = textwrap.dedent(r'''
            #include <cassert>
            #include <cJSON.h>
            #include <string>

            struct Protocol {
                static std::string ExtractHelloLanguage(const std::string& hello_json);
                static bool ShouldCloseForLanguageChange(const std::string& session_language,
                                                         const std::string& board_language,
                                                         const std::string& target_language);
            };
        ''') + proto_helpers + textwrap.dedent(r'''
            int main() {
                assert(Protocol::ExtractHelloLanguage(R"({"type":"hello","language":"zh"})") == "zh");
                assert(Protocol::ExtractHelloLanguage(R"({"type":"hello","language":"en"})") == "en");
                assert(Protocol::ExtractHelloLanguage(R"({"type":"hello","language":"auto"})") == "auto");
                assert(Protocol::ExtractHelloLanguage(R"({"type":"hello"})") == "");
                assert(Protocol::ExtractHelloLanguage(R"({"type":"hello","language":123})") == "");
                assert(Protocol::ExtractHelloLanguage("") == "");
                assert(Protocol::ExtractHelloLanguage("{bad") == "");

                // Stale "en" session must be closed when switching to "zh".
                assert(Protocol::ShouldCloseForLanguageChange("en", "zh", "zh") == true);
                // Brand-new "zh" session must NOT be killed by delayed "zh" callback.
                assert(Protocol::ShouldCloseForLanguageChange("zh", "zh", "zh") == false);
                // Brand-new "zh" session must NOT be killed by stale intermediate "auto" callback.
                assert(Protocol::ShouldCloseForLanguageChange("zh", "zh", "auto") == false);
                // Session opened without language field should be refreshed when board sets one.
                assert(Protocol::ShouldCloseForLanguageChange("", "zh", "zh") == true);
                // Fallback to target_language when board returns empty string.
                assert(Protocol::ShouldCloseForLanguageChange("en", "", "zh") == true);
                assert(Protocol::ShouldCloseForLanguageChange("zh", "", "zh") == false);
                return 0;
            }
        ''')
        (build / "proto_lang.cc").write_text(proto_harness)
        cls.proto_bin = build / "proto_lang"
        res = subprocess.run(
            compiler + ["-std=c++23", "-fno-exceptions", *flags,
                        str(build / "proto_lang.cc"), *libs, "-o", str(cls.proto_bin)],
            capture_output=True, text=True,
        )
        if res.returncode:
            raise RuntimeError(f"Protocol language host compile failed:\n{res.stderr}")

        # 2) Compile real WatcherSettingsUi close/flush/schedule/dtor/commit methods
        ui_src = (ROOT / "main/boards/sensecap-watcher/watcher_settings_ui.cc").read_text()

        def extract_fn(marker, next_marker):
            s = ui_src.index(marker)
            e = ui_src.index(next_marker, s)
            return ui_src[s:e]

        dtor = extract_fn("WatcherSettingsUi::~WatcherSettingsUi()", "\nWatcherLanguageMode WatcherSettingsUi::DefaultLanguageMode()")
        sched = extract_fn("void WatcherSettingsUi::ScheduleNvsCommit()", "\nvoid WatcherSettingsUi::DispatchAsyncNvsCommit()")
        commit = extract_fn("void WatcherSettingsUi::CommitPendingSettings()", "\nvoid WatcherSettingsUi::FlushPendingChanges()")
        flush = extract_fn("void WatcherSettingsUi::FlushPendingChanges()", "\nvoid WatcherSettingsUi::Open(")
        close_fn = extract_fn("void WatcherSettingsUi::Close(bool animated)", "\nvoid WatcherSettingsUi::FinishClose()")
        finish_fn = extract_fn("void WatcherSettingsUi::FinishClose()", "\nvoid WatcherSettingsUi::BuildQuickSettingsPage()")

        ui_harness = textwrap.dedent(r'''
            #include <atomic>
            #include <cassert>
            #include <cmath>
            #include <functional>
            #include <mutex>
            #include <string>
            #include <vector>

            #define TAG "test"
            #define ESP_LOGI(...) do {} while (0)
            #define pdMS_TO_TICKS(ms) (ms)
            static void vTaskDelay(int) {}

            static int g_timer_stops = 0;
            static int g_timer_starts = 0;
            static int g_timer_deletes = 0;
            static int g_nvs_writes = 0;
            static std::vector<std::string> g_events;
            static std::vector<std::string> g_lang_callbacks;
            static std::function<void()> g_on_nvs_write;

            struct FakeTimer {};
            using esp_timer_handle_t = FakeTimer*;
            static void esp_timer_stop(esp_timer_handle_t) { ++g_timer_stops; g_events.push_back("timer_stop"); }
            static void esp_timer_start_once(esp_timer_handle_t, int64_t) { ++g_timer_starts; g_events.push_back("timer_start"); }
            static void esp_timer_delete(esp_timer_handle_t) { ++g_timer_deletes; g_events.push_back("timer_delete"); }

            struct Settings {
                std::string ns;
                Settings(const char* n, bool) : ns(n) {}
                void SetInt(const char*, int) { ++g_nvs_writes; g_events.push_back("nvs_write:" + ns); }
                void SetString(const char*, const char* v) {
                    ++g_nvs_writes;
                    g_events.push_back("nvs_write:" + ns + "=" + v);
                    if (g_on_nvs_write) {
                        auto cb = std::move(g_on_nvs_write);
                        g_on_nvs_write = nullptr;
                        cb();
                    }
                }
            };

            struct SscmaCamera { void SetVisionWakeMode(int) { ++g_nvs_writes; g_events.push_back("vision_apply"); } };
            struct LcdDisplay {};
            struct DisplayLockGuard { explicit DisplayLockGuard(LcdDisplay*) {} };

            struct FakeObj { int x = 0; int y = 0; };
            using lv_obj_t = FakeObj;
            struct lv_anim_t {
                void* var = nullptr;
                int duration = 0;
                void* path_cb = nullptr;
                int start = 0;
                int end = 0;
                void* exec_cb = nullptr;
                void (*completed_cb)(lv_anim_t*) = nullptr;
                void* user_data = nullptr;
            };
            static lv_anim_t g_last_anim;
            static int g_anim_starts = 0;
            static int g_obj_deletes = 0;
            static void lv_anim_init(lv_anim_t* a) { *a = lv_anim_t{}; }
            static void lv_anim_set_var(lv_anim_t* a, void* v) { a->var = v; }
            static void lv_anim_set_duration(lv_anim_t* a, int d) { a->duration = d; }
            static void lv_anim_set_path_cb(lv_anim_t* a, void* p) { a->path_cb = p; }
            static void lv_anim_set_values(lv_anim_t* a, int s, int e) { a->start = s; a->end = e; }
            static void lv_anim_set_exec_cb(lv_anim_t* a, void (*e)(void*, int32_t)) { a->exec_cb = reinterpret_cast<void*>(e); }
            static void lv_anim_set_completed_cb(lv_anim_t* a, void (*cb)(lv_anim_t*)) { a->completed_cb = cb; }
            static void lv_anim_set_user_data(lv_anim_t* a, void* u) { a->user_data = u; }
            static void lv_anim_start(lv_anim_t* a) { g_last_anim = *a; ++g_anim_starts; g_events.push_back("anim_start"); }
            static void lv_anim_delete(lv_obj_t*, void*) {}
            static void lv_obj_del(lv_obj_t*) { ++g_obj_deletes; g_events.push_back("obj_del"); }
            static int lv_obj_get_x(lv_obj_t* o) { return o->x; }
            static int lv_obj_get_y(lv_obj_t* o) { return o->y; }
            static void* lv_anim_path_ease_in = nullptr;
            static void anim_x_cb(void*, int32_t) {}
            static void anim_y_cb(void*, int32_t) {}
            static constexpr int kScreenSize = 412;

            enum class DrawerState { Closed, Opening, Open, Closing };
            enum class WatcherSettingsPage { QuickSettings, VisionMode, Parameters };
            enum class WatcherLanguageMode { Zh = 0, En = 1, Auto = 2 };

            struct WatcherSettingsUi {
                using CloseCallback = std::function<void()>;
                using LanguageChangedCallback = std::function<void(const std::string&)>;

                static const char* LanguageModeToCode(WatcherLanguageMode mode) {
                    return mode == WatcherLanguageMode::Zh ? "zh" : (mode == WatcherLanguageMode::En ? "en" : "auto");
                }

                mutable std::recursive_mutex mutex_;
                LcdDisplay* display_ = nullptr;
                SscmaCamera* camera_ = nullptr;
                CloseCallback close_cb_;
                LanguageChangedCallback language_changed_cb_;
                DrawerState drawer_state_ = DrawerState::Closed;
                WatcherSettingsPage current_page_ = WatcherSettingsPage::QuickSettings;
                FakeObj* root_ = nullptr;
                FakeObj* content_card_ = nullptr;
                FakeObj* title_label_ = nullptr;
                esp_timer_handle_t nvs_timer_ = nullptr;
                bool dismiss_tracking_ = false;
                WatcherLanguageMode language_mode_ = WatcherLanguageMode::Zh;
                WatcherLanguageMode committed_language_mode_ = WatcherLanguageMode::Zh;
                int pending_brightness_ = 80;
                int pending_vision_mode_ = 0;
                float pending_threshold_ = 0.60f;
                int pending_interval_ = 5;
                bool dirty_brightness_ = false;
                bool dirty_threshold_ = false;
                bool dirty_interval_ = false;
                bool dirty_vision_mode_ = false;
                bool dirty_language_ = false;
                std::atomic<bool> commit_task_running_{false};
                int dispatch_calls_ = 0;

                ~WatcherSettingsUi();
                void ClearWidgetPointers() {}
                void ScheduleNvsCommit();
                void DispatchAsyncNvsCommit() {
                    ++dispatch_calls_;
                    g_events.push_back("dispatch_nvs");
                }
                void CommitPendingSettings();
                void FlushPendingChanges();
                void Close(bool animated = true);
                void FinishClose();
            };
        ''') + dtor + sched + commit + flush + close_fn + finish_fn + textwrap.dedent(r'''
            static void reset_counters() {
                g_timer_stops = g_timer_starts = g_timer_deletes = g_nvs_writes = 0;
                g_anim_starts = g_obj_deletes = 0;
                g_events.clear();
                g_lang_callbacks.clear();
                g_on_nvs_write = nullptr;
                g_last_anim = lv_anim_t{};
            }

            int main() {
                // Case 1: Animated close must stop nvs_timer_ and perform 0 dispatches
                // until FinishClose() runs after the 200ms exit animation completes.
                {
                    reset_counters();
                    FakeTimer timer;
                    FakeObj root;
                    WatcherSettingsUi ui;
                    ui.nvs_timer_ = &timer;
                    ui.root_ = &root;
                    ui.drawer_state_ = DrawerState::Open;
                    ui.language_mode_ = WatcherLanguageMode::Zh;
                    ui.committed_language_mode_ = WatcherLanguageMode::En;
                    ui.dirty_language_ = true;

                    ui.Close(true);
                    assert(ui.drawer_state_ == DrawerState::Closing);
                    assert(g_timer_stops == 1);
                    assert(g_anim_starts == 1);
                    assert(ui.dispatch_calls_ == 0);
                    assert(g_nvs_writes == 0);

                    // Even if a slider callback fires during Closing, timer must not re-arm.
                    ui.ScheduleNvsCommit();
                    assert(g_timer_starts == 0);

                    // Once animation finishes, obj is deleted before async commit is dispatched.
                    assert(g_last_anim.completed_cb != nullptr);
                    g_last_anim.completed_cb(&g_last_anim);
                    assert(ui.drawer_state_ == DrawerState::Closed);
                    assert(ui.root_ == nullptr);
                    assert(g_obj_deletes == 1);
                    assert(ui.dispatch_calls_ == 1);
                    assert(g_events.size() >= 2);
                    size_t del_pos = 999, disp_pos = 999;
                    for (size_t i = 0; i < g_events.size(); ++i) {
                        if (g_events[i] == "obj_del") del_pos = i;
                        if (g_events[i] == "dispatch_nvs") disp_pos = i;
                    }
                    assert(del_pos < disp_pos);
                }

                // Case 2: Non-animated close flushes immediately inside FinishClose().
                {
                    reset_counters();
                    FakeTimer timer;
                    FakeObj root;
                    WatcherSettingsUi ui;
                    ui.nvs_timer_ = &timer;
                    ui.root_ = &root;
                    ui.drawer_state_ = DrawerState::Open;
                    ui.dirty_brightness_ = true;

                    ui.Close(false);
                    assert(ui.drawer_state_ == DrawerState::Closed);
                    assert(g_anim_starts == 0);
                    assert(g_obj_deletes == 1);
                    assert(g_timer_stops == 1);
                    assert(ui.dispatch_calls_ == 1);
                }

                // Case 3: Destructor during Closing animation still commits dirty changes.
                {
                    reset_counters();
                    FakeTimer timer;
                    FakeObj root;
                    {
                        WatcherSettingsUi ui;
                        ui.nvs_timer_ = &timer;
                        ui.root_ = &root;
                        ui.drawer_state_ = DrawerState::Closing;
                        ui.language_mode_ = WatcherLanguageMode::Zh;
                        ui.committed_language_mode_ = WatcherLanguageMode::En;
                        ui.dirty_language_ = true;
                        ui.language_changed_cb_ = [](const std::string& c) { g_lang_callbacks.push_back(c); };
                    }
                    assert(g_timer_deletes == 1);
                    assert(g_nvs_writes == 1);
                    assert(g_lang_callbacks.size() == 1 && g_lang_callbacks[0] == "zh");
                }

                // Case 4: Superseded intermediate language change (en -> auto -> zh during NVS write)
                // only invokes language_changed_cb_ once for the final settled value ("zh").
                {
                    reset_counters();
                    WatcherSettingsUi ui;
                    ui.committed_language_mode_ = WatcherLanguageMode::En;
                    ui.language_mode_ = WatcherLanguageMode::Auto;
                    ui.dirty_language_ = true;
                    ui.language_changed_cb_ = [](const std::string& c) { g_lang_callbacks.push_back(c); };
                    g_on_nvs_write = [&ui]() {
                        ui.language_mode_ = WatcherLanguageMode::Zh;
                        ui.dirty_language_ = true;
                    };
                    ui.CommitPendingSettings();
                    assert(g_lang_callbacks.size() == 1);
                    assert(g_lang_callbacks[0] == "zh");
                }

                return 0;
            }
        ''')
        (build / "ui_close_race.cc").write_text(ui_harness)
        cls.ui_bin = build / "ui_close_race"
        res = subprocess.run(
            compiler + ["-std=c++23", "-fno-exceptions",
                        str(build / "ui_close_race.cc"), "-o", str(cls.ui_bin)],
            capture_output=True, text=True,
        )
        if res.returncode:
            raise RuntimeError(f"Watcher UI close host compile failed:\n{res.stderr}")

    def test_protocol_hello_language_extraction_and_stale_guard(self):
        subprocess.run([str(self.proto_bin)], check=True)

    def test_close_defers_nvs_commit_and_suppresses_superseded_lang_cb(self):
        subprocess.run([str(self.ui_bin)], check=True)


if __name__ == "__main__":
    unittest.main()
