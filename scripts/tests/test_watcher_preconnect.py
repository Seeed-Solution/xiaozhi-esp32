"""Host-side C++23 unit & sanitizer tests for SenseCAP Watcher preconnect and async tool safety.

Compiles extracted production C++ segments directly from:
  - main/boards/sensecap-watcher/face_recognition.h
  - main/boards/sensecap-watcher/face_recognition.cc
  - main/boards/sensecap-watcher/sscma_camera.h
  - main/boards/sensecap-watcher/sscma_camera.cc

Runs with ASan+UBSan and TSan (where supported by the host toolchain).
"""

import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
WATCHER_DIR = ROOT / "main/boards/sensecap-watcher"


def extract_between(text: str, start_marker: str, end_marker: str) -> str:
    start = text.index(start_marker)
    end = text.index(end_marker, start) + len(end_marker)
    return text[start:end]


def extract_block(text: str, marker: str, occurrence: int = 0) -> str:
    pos = -1
    for _ in range(occurrence + 1):
        pos = text.index(marker, pos + 1)
    brace = text.index("{", pos)
    depth = 0
    for i in range(brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[pos : i + 1]
    raise ValueError(f"Unclosed block for marker: {marker!r}")


def find_compiler():
    candidates = []
    if "CXX" in os.environ:
        candidates.append(shlex.split(os.environ["CXX"]))
    candidates.extend([["g++"], ["clang++"], ["c++"]])
    for cmd in candidates:
        if cmd and shutil.which(cmd[0]) is not None:
            return cmd
    raise RuntimeError("No host C++23 compiler found (g++/clang++/c++)")


def compile_and_run(
    test_case: unittest.TestCase,
    code: str,
    extra_flags=(),
    env_overrides=None,
):
    compiler = find_compiler()
    with tempfile.TemporaryDirectory() as directory:
        src = Path(directory) / "test.cc"
        exe = Path(directory) / "test_bin"
        src.write_text(code, encoding="utf8")
        compile_cmd = [
            *compiler,
            "-std=c++23",
            "-O1",
            "-g",
            "-Wall",
            "-Wextra",
            "-Wno-unused-parameter",
            "-Wno-unused-variable",
            "-pthread",
            *extra_flags,
            str(src),
            "-o",
            str(exe),
        ]
        compiled = subprocess.run(compile_cmd, capture_output=True, text=True)
        test_case.assertEqual(
            compiled.returncode,
            0,
            f"Compile failed:\nCMD: {' '.join(compile_cmd)}\nSTDOUT:\n{compiled.stdout}\nSTDERR:\n{compiled.stderr}",
        )
        run_env = os.environ.copy()
        if env_overrides:
            run_env.update(env_overrides)
        result = subprocess.run([str(exe)], capture_output=True, text=True, env=run_env, timeout=45)
        test_case.assertEqual(
            result.returncode,
            0,
            f"Run failed (rc={result.returncode}):\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )


def load_watcher_sources():
    face_h = (WATCHER_DIR / "face_recognition.h").read_text(encoding="utf8")
    face_cc = (WATCHER_DIR / "face_recognition.cc").read_text(encoding="utf8")
    cam_h = (WATCHER_DIR / "sscma_camera.h").read_text(encoding="utf8")
    cam_cc = (WATCHER_DIR / "sscma_camera.cc").read_text(encoding="utf8")
    return face_h, face_cc, cam_h, cam_cc


def build_common_stubs(policy_code: str) -> str:
    return f"""
#include <atomic>
#include <cassert>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <expected>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#define TAG "Test"
static std::mutex g_log_mutex;
static std::vector<std::string> g_info_logs;
#define ESP_LOGI(tag, fmt, ...) do {{ \\
    char _buf[256]; \\
    std::snprintf(_buf, sizeof(_buf), fmt, ##__VA_ARGS__); \\
    std::lock_guard<std::mutex> _lk(g_log_mutex); \\
    g_info_logs.emplace_back(_buf); \\
}} while (0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGD(...) ((void)0)
#define ESP_OK 0
#define ESP_FAIL -1
#define pdPASS 1
#define pdMS_TO_TICKS(ms) (ms)
#define IMG_JPEG_BUF_SIZE (48 * 1024)
#define MALLOC_CAP_INTERNAL 1
#define MALLOC_CAP_SPIRAM 2
#define MALLOC_CAP_8BIT 4

using esp_err_t = int;

enum DeviceState {{
    kDeviceStateUnknown = 0,
    kDeviceStateIdle,
    kDeviceStateConnecting,
    kDeviceStateListening,
    kDeviceStateSpeaking,
    kDeviceStateUpgrading,
}};

static std::atomic<int64_t> g_now_us{{1000000}};
static int64_t esp_timer_get_time() {{ return g_now_us.load(std::memory_order_relaxed); }}

static std::atomic<size_t> g_free_internal_sram{{64 * 1024}};
static std::atomic<size_t> g_live_allocs{{0}};
static std::atomic<int> g_fail_malloc_after{{-1}};
static std::atomic<int> g_malloc_calls{{0}};

static void* heap_caps_malloc(size_t size, uint32_t) {{
    int fail_at = g_fail_malloc_after.load(std::memory_order_relaxed);
    int call = g_malloc_calls.fetch_add(1, std::memory_order_relaxed);
    if (fail_at >= 0 && call == fail_at) {{
        return nullptr;
    }}
    void* p = std::malloc(size);
    if (p) {{
        g_live_allocs.fetch_add(1, std::memory_order_relaxed);
    }}
    return p;
}}

static void heap_caps_free(void* p) {{
    if (p) {{
        g_live_allocs.fetch_sub(1, std::memory_order_relaxed);
        std::free(p);
    }}
}}

static size_t heap_caps_get_free_size(uint32_t) {{
    return g_free_internal_sram.load(std::memory_order_relaxed);
}}

{policy_code}
"""


def build_preconnect_driver() -> str:
    face_h, face_cc, _, cam_cc = load_watcher_sources()
    policy = extract_between(
        face_h,
        "// === BEGIN WATCHER PRECONNECT POLICY (ESP-IDF independent) ===",
        "// === END WATCHER PRECONNECT POLICY ===",
    )
    notify_present = extract_block(face_cc, "bool FaceRecognition::NotifyFacePresent()")
    notify_no_face = extract_block(face_cc, "void FaceRecognition::NotifyNoFace()")

    # Extract the real face-path preconnect block inside callback.on_event
    face_trigger_start = cam_cc.index("const bool face_rising_edge = face_rec.NotifyFacePresent();")
    face_trigger_end = cam_cc.index("for (int i = 0; i < face_count; i++)", face_trigger_start)
    face_trigger_code = cam_cc[face_trigger_start:face_trigger_end]

    # Extract the real object-detection state machine and preconnect trigger
    obj_sm_start = cam_cc.index("bool object_started_validating = false;")
    obj_sm_end = cam_cc.index("if( is_need_wake )", obj_sm_start)
    obj_sm_code = cam_cc[obj_sm_start:obj_sm_end]

    set_vision_mode = extract_block(cam_cc, "void SscmaCamera::SetVisionWakeMode(")
    pause_inference = extract_block(cam_cc, "void SscmaCamera::PauseInference()")
    resume_inference = extract_block(cam_cc, "void SscmaCamera::ResumeInference()")

    stubs = build_common_stubs(policy)
    return f"""
{stubs}

static int g_preconnect_calls = 0;
static int g_wake_calls = 0;
static int g_drop_events_calls = 0;
static std::function<void()> g_on_preconnect;

struct Settings {{
    Settings(const char*, bool) {{}}
    void SetInt(const char*, int) {{}}
}};

struct Application {{
    std::atomic<DeviceState> state{{kDeviceStateIdle}};
    static Application& GetInstance() {{
        static Application inst;
        return inst;
    }}
    DeviceState GetDeviceState() const {{ return state.load(std::memory_order_acquire); }}
    void PreconnectAudioChannel() {{
        ++g_preconnect_calls;
        if (g_on_preconnect) {{
            g_on_preconnect();
        }}
    }}
    void Schedule(std::function<void()> fn) {{
        ++g_wake_calls;
        if (fn) fn();
    }}
    void WakeWordInvoke(const std::string&) {{}}
}};

enum class FaceDetectionState {{
    DETECTING,
    COOLDOWN,
}};

struct VotingStub {{
    void Clear() {{}}
}};

class FaceRecognition {{
public:
    static FaceRecognition& GetInstance() {{
        static FaceRecognition inst;
        return inst;
    }}
    FaceDetectionState state_ = FaceDetectionState::DETECTING;
    bool enabled_ = true;
    bool familiar_mode_ = false;
    int64_t cooldown_start_time_ = 0;
    int64_t cooldown_duration_us_ = 5000000;
    int64_t last_face_seen_us_ = 0;
    int64_t unknown_grace_start_us_ = 0;
    std::string last_notified_name_;
    VotingStub voting_buffer_;
    static constexpr int64_t kFaceGoneDebounceUs = watcher_preconnect::kFaceGoneDebounceUs;
    watcher_preconnect::FacePresenceEdge face_presence_;
    mutable std::mutex state_mutex_;

    bool NotifyFacePresent();
    void NotifyNoFace();
    void SetEnabled(bool enabled) {{
        std::lock_guard<std::mutex> lock(state_mutex_);
        enabled_ = enabled;
    }}
    void SetFamiliarMode(bool enabled) {{
        std::lock_guard<std::mutex> lock(state_mutex_);
        familiar_mode_ = enabled;
    }}
    bool IsEnabled() const {{
        std::lock_guard<std::mutex> lock(state_mutex_);
        return enabled_;
    }}
    bool IsInCooldown() const {{
        std::lock_guard<std::mutex> lock(state_mutex_);
        return state_ == FaceDetectionState::COOLDOWN;
    }}
}};

{notify_present}
{notify_no_face}

struct ModelStub {{
    const char* classes[8] = {{nullptr}};
}};

struct SscmaCamera {{
    enum DetectionState {{ IDLE, VALIDATING, COOLDOWN }};
    enum VisionWakeMode {{
        VISION_OFF = 0,
        VISION_OBJECT = 1,
        VISION_FACE = 2,
        VISION_FACE_DND = 3,
    }};
    static constexpr int INFERENCE_PAUSE_TIMEOUT_SEC = 300;
    DetectionState detection_state = IDLE;
    int64_t state_start_time = 0;
    int64_t last_detected_time = 0;
    int detect_debounce_sec = 1;
    std::atomic<int> detect_duration_sec{{3}};
    std::atomic<int> detect_invoke_interval_sec{{5}};
    std::atomic<int> inference_en{{1}};
    std::atomic<bool> face_recognition_en_{{true}};
    std::atomic<bool> face_model_available_{{true}};
    std::atomic<bool> single_shot_pending_{{false}};
    std::atomic<bool> capture_in_progress_{{false}};
    std::atomic<bool> inference_paused_{{false}};
    std::atomic<int64_t> inference_paused_at_{{0}};
    std::atomic<bool> sscma_restarted_{{false}};
    std::atomic<bool> himax_face_warm_{{false}};
    bool paused_inference_en_ = false;
    bool paused_face_recognition_en_ = false;
    std::mutex pause_state_mutex_;
    watcher_preconnect::ObjectPreconnectArmer object_preconnect_armer_;
    std::atomic<bool> object_preconnect_armer_reset_pending_{{false}};
    ModelStub* model = nullptr;
    int model_class_cnt = 0;

    static void SetDropEvents(bool) {{ ++g_drop_events_calls; }}
    void SetVisionWakeMode(int mode);
    void PauseInference();
    void ResumeInference();
}};

{set_vision_mode}
{pause_inference}
{resume_inference}

static void RunFaceFrame(SscmaCamera* self, FaceRecognition& face_rec, int face_count) {{
    if (face_count > 0) {{
        {face_trigger_code}
    }} else {{
        face_rec.NotifyNoFace();
    }}
}}

static bool RunObjectFrame(SscmaCamera* self, bool is_object_detected, int detect_target) {{
    bool is_need_wake = false;
    int64_t cur_tm = esp_timer_get_time();
    const int detect_duration_sec = self->detect_duration_sec.load();
    const int detect_invoke_interval_sec = self->detect_invoke_interval_sec.load();
    {obj_sm_code}
    return is_need_wake;
}}

static void ResetGlobals() {{
    g_preconnect_calls = 0;
    g_wake_calls = 0;
    g_drop_events_calls = 0;
    {{
        std::lock_guard<std::mutex> _lk(g_log_mutex);
        g_info_logs.clear();
    }}
    g_on_preconnect = nullptr;
    g_free_internal_sram.store(64 * 1024);
    g_now_us.store(1000000);
    Application::GetInstance().state.store(kDeviceStateIdle);
}}

int main() {{
    // 1. Human semantic target allowlist (conservative)
    assert(watcher_preconnect::IsHumanSemanticTarget("person"));
    assert(watcher_preconnect::IsHumanSemanticTarget("Person"));
    assert(watcher_preconnect::IsHumanSemanticTarget("FACE"));
    assert(watcher_preconnect::IsHumanSemanticTarget("human_face"));
    assert(watcher_preconnect::IsHumanSemanticTarget("human face"));
    assert(watcher_preconnect::IsHumanSemanticTarget("people"));
    assert(watcher_preconnect::IsHumanSemanticTarget("human"));
    assert(watcher_preconnect::IsHumanSemanticTarget("pedestrian"));
    assert(watcher_preconnect::IsHumanSemanticTarget("  person  "));

    assert(!watcher_preconnect::IsHumanSemanticTarget(nullptr));
    assert(!watcher_preconnect::IsHumanSemanticTarget(""));
    assert(!watcher_preconnect::IsHumanSemanticTarget("   "));
    assert(!watcher_preconnect::IsHumanSemanticTarget("cat"));
    assert(!watcher_preconnect::IsHumanSemanticTarget("car"));
    assert(!watcher_preconnect::IsHumanSemanticTarget("cup"));
    assert(!watcher_preconnect::IsHumanSemanticTarget("personal"));
    assert(!watcher_preconnect::IsHumanSemanticTarget("interface"));
    assert(!watcher_preconnect::IsHumanSemanticTarget("surface"));

    // 2. Object path: edge-only IDLE->VALIDATING, single miss debounced, leave & return retriggers
    {{
        ResetGlobals();
        ModelStub model;
        model.classes[0] = "person";
        model.classes[1] = "cat";
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 2;

        // First appearance -> triggers once, never drops events
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);
        assert(g_drop_events_calls == 0);

        // Staying in VALIDATING (even past 30s) -> does not retrigger
        g_now_us.fetch_add(500000);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);

        // Single missed frame (< 1s debounce) -> stays VALIDATING, no retrigger
        g_now_us.fetch_add(200000);
        assert(!RunObjectFrame(&cam, false, 0));
        g_now_us.fetch_add(200000);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);

        // Leave past debounce -> back to IDLE; return after only 1.3s absent (< 10s re-arm)
        // -> enters VALIDATING again (normal wake unaffected) but must NOT re-preconnect.
        g_now_us.fetch_add(1100000);
        assert(!RunObjectFrame(&cam, false, 0));
        assert(cam.detection_state == SscmaCamera::IDLE);
        g_now_us.fetch_add(200000);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(cam.detection_state == SscmaCamera::VALIDATING);
        assert(g_preconnect_calls == 1);

        // Continuously observed no-target frames spanning >= 10s -> re-arms and retriggers once
        for (int i = 0; i < 20; ++i) {{
            g_now_us.fetch_add(500000);
            assert(!RunObjectFrame(&cam, false, 0));
        }}
        assert(cam.detection_state == SscmaCamera::IDLE);
        assert(!cam.object_preconnect_armer_.armed);  // 9.5s elapsed since first no-target frame
        g_now_us.fetch_add(500000);
        assert(!RunObjectFrame(&cam, false, 0));
        assert(cam.object_preconnect_armer_.armed);   // 10.0s elapsed
        g_now_us.fetch_add(200000);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 2);

        // COOLDOWN -> never triggers
        cam.detection_state = SscmaCamera::COOLDOWN;
        cam.state_start_time = g_now_us.load();
        g_now_us.fetch_add(100000);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 2);

        // Non-human target ("cat"), out-of-bounds target, and null model -> never trigger
        auto check_invalid_target = [&](ModelStub* m, int cnt, int target) {{
            cam.model = m;
            cam.model_class_cnt = cnt;
            cam.detection_state = SscmaCamera::IDLE;
            cam.object_preconnect_armer_.Reset();
            assert(!RunObjectFrame(&cam, true, target));
            assert(g_preconnect_calls == 2);
        }};
        check_invalid_target(&model, 2, 1);
        check_invalid_target(&model, 2, -1);
        check_invalid_target(&model, 2, 5);
        check_invalid_target(nullptr, 0, 0);
    }}

    // 2b. Object path jitter: present 1.5s / absent 1.5s alternating for > 2 min (150s)
    //     -> preconnects ONLY ONCE, never spams reconnects.
    {{
        ResetGlobals();
        ModelStub model;
        model.classes[0] = "person";
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 1;

        for (int cycle = 0; cycle < 50; ++cycle) {{  // 50 * 3s = 150s (> 2 min)
            // Present for 1.5s (3 frames at 500ms)
            for (int f = 0; f < 3; ++f) {{
                assert(!RunObjectFrame(&cam, true, 0));
                g_now_us.fetch_add(500000);
            }}
            // Absent for 1.5s (3 frames at 500ms; enough to return to IDLE after 1s debounce)
            for (int f = 0; f < 3; ++f) {{
                assert(!RunObjectFrame(&cam, false, 0));
                g_now_us.fetch_add(500000);
            }}
            assert(cam.detection_state == SscmaCamera::IDLE);
        }}
        assert(g_preconnect_calls == 1);

        // Now target stays absent for 10s of continuous observed frames -> re-arms!
        for (int f = 0; f < 21; ++f) {{  // 20 * 500ms = 10s
            assert(!RunObjectFrame(&cam, false, 0));
            g_now_us.fetch_add(500000);
        }}
        assert(cam.object_preconnect_armer_.armed);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 2);
    }}

    // 2c. Object path: 60s inference pause (no frames) must NOT count as absence!
    {{
        ResetGlobals();
        ModelStub model;
        model.classes[0] = "person";
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 1;

        // First appearance fires preconnect #1
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);

        // Inference pauses for 60s with NO frames; same target is still there on resume
        g_now_us.fetch_add(60LL * 1000000);
        cam.detection_state = SscmaCamera::IDLE;
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);

        // Even with one no-target frame BEFORE a 60s silent pause and one AFTER,
        // the silent pause must NOT credit 60s toward the 10s absence timer.
        g_now_us.fetch_add(500000);
        assert(!RunObjectFrame(&cam, false, 0));
        g_now_us.fetch_add(60LL * 1000000);
        assert(!RunObjectFrame(&cam, false, 0));
        assert(!cam.object_preconnect_armer_.armed);
        cam.detection_state = SscmaCamera::IDLE;
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);

        // After resuming, observing >= 10s of continuous no-target frames re-arms once
        for (int f = 0; f < 21; ++f) {{
            g_now_us.fetch_add(500000);
            assert(!RunObjectFrame(&cam, false, 0));
        }}
        cam.detection_state = SscmaCamera::IDLE;
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 2);
    }}

    // 2d. Normal wake timing unaffected when preconnect is suppressed by re-arm debounce
    {{
        ResetGlobals();
        ModelStub model;
        model.classes[0] = "person";
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 1;

        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);
        g_now_us.fetch_add(1500000);
        assert(!RunObjectFrame(&cam, false, 0));
        g_now_us.fetch_add(1500000);
        assert(!RunObjectFrame(&cam, false, 0));
        assert(cam.detection_state == SscmaCamera::IDLE);

        // Returns after only 3s absent: no preconnect, but still wakes at 3s duration
        g_now_us.fetch_add(200000);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);
        g_now_us.fetch_add(3000000);
        assert(RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);
    }}

    // 3. Object path gating: non-Idle, single_shot, capture, paused, mode off, low SRAM (24KB)
    {{
        assert(watcher_preconnect::kPreconnectMinFreeInternalSramBytes == 24 * 1024);
        ModelStub model;
        model.classes[0] = "face";

        auto check_blocked = [&](auto mutate) {{
            ResetGlobals();
            SscmaCamera cam;
            cam.model = &model;
            cam.model_class_cnt = 1;
            mutate(cam);
            RunObjectFrame(&cam, true, 0);
            assert(g_preconnect_calls == 0);
        }};

        check_blocked([](SscmaCamera&) {{ Application::GetInstance().state.store(kDeviceStateListening); }});
        check_blocked([](SscmaCamera&) {{ Application::GetInstance().state.store(kDeviceStateSpeaking); }});
        check_blocked([](SscmaCamera&) {{ Application::GetInstance().state.store(kDeviceStateConnecting); }});
        check_blocked([](SscmaCamera&) {{ Application::GetInstance().state.store(kDeviceStateUpgrading); }});
        check_blocked([](SscmaCamera& c) {{ c.single_shot_pending_.store(true); }});
        check_blocked([](SscmaCamera& c) {{ c.capture_in_progress_.store(true); }});
        check_blocked([](SscmaCamera& c) {{ c.inference_paused_.store(true); }});
        check_blocked([](SscmaCamera& c) {{ c.inference_en.store(0); }});

        // 23 KB blocked and logs once with actual free & threshold; staying in
        // VALIDATING must NOT emit additional skip logs.
        ResetGlobals();
        {{
            SscmaCamera low_sram_cam;
            low_sram_cam.model = &model;
            low_sram_cam.model_class_cnt = 1;
            g_free_internal_sram.store(23 * 1024);
            RunObjectFrame(&low_sram_cam, true, 0);
            assert(g_preconnect_calls == 0);
            assert(low_sram_cam.object_preconnect_armer_.armed);
            g_now_us.fetch_add(200000);
            RunObjectFrame(&low_sram_cam, true, 0);
            g_now_us.fetch_add(200000);
            RunObjectFrame(&low_sram_cam, true, 0);
            int skip_logs = 0;
            for (const auto& line : g_info_logs) {{
                if (line.find("Skip object preconnect: low internal SRAM") != std::string::npos) {{
                    assert(line.find("23552") != std::string::npos);
                    assert(line.find("24576") != std::string::npos);
                    ++skip_logs;
                }}
            }}
            assert(skip_logs == 1);
        }}

        // 24 KB - 1 blocked; exact 24 KB triggers
        check_blocked([](SscmaCamera&) {{ g_free_internal_sram.store(24 * 1024 - 1); }});

        ResetGlobals();
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 1;
        g_free_internal_sram.store(24 * 1024);
        RunObjectFrame(&cam, true, 0);
        assert(g_preconnect_calls == 1);
        assert(!cam.object_preconnect_armer_.armed);
        for (const auto& line : g_info_logs) {{
            assert(line.find("Skip object preconnect") == std::string::npos);
        }}
    }}

    // 3b. Arming must NOT be consumed by non-human target, low SRAM, or non-Idle
    {{
        // Cat first, then person -> person still preconnects!
        ResetGlobals();
        ModelStub model;
        model.classes[0] = "person";
        model.classes[1] = "cat";
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 2;

        assert(!RunObjectFrame(&cam, true, 1));  // cat -> IDLE->VALIDATING
        assert(g_preconnect_calls == 0);
        assert(cam.object_preconnect_armer_.armed);

        // Cat leaves (>1s debounce) back to IDLE, then person arrives (<10s later)
        g_now_us.fetch_add(1200000);
        assert(!RunObjectFrame(&cam, false, 1));
        assert(cam.detection_state == SscmaCamera::IDLE);
        g_now_us.fetch_add(200000);
        assert(!RunObjectFrame(&cam, true, 0));  // person -> must preconnect!
        assert(g_preconnect_calls == 1);
        assert(!cam.object_preconnect_armer_.armed);
    }}
    {{
        // 23KB skips without consuming arming; once memory recovers to 32KB,
        // the next IDLE->VALIDATING preconnects!
        ResetGlobals();
        ModelStub model;
        model.classes[0] = "person";
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 1;

        g_free_internal_sram.store(23 * 1024);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 0);
        assert(cam.object_preconnect_armer_.armed);

        g_now_us.fetch_add(1200000);
        assert(!RunObjectFrame(&cam, false, 0));
        assert(cam.detection_state == SscmaCamera::IDLE);
        g_free_internal_sram.store(32 * 1024);
        g_now_us.fetch_add(200000);
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);
        assert(!cam.object_preconnect_armer_.armed);
    }}
    {{
        // Mode 1 triggers once -> switch to 0 -> switch back to 1 -> first arrival preconnects!
        // Mode 1 triggers once -> switch to 2 -> switch back to 1 -> first arrival preconnects!
        for (int other_mode : {{SscmaCamera::VISION_OFF, SscmaCamera::VISION_FACE}}) {{
            ResetGlobals();
            ModelStub model;
            model.classes[0] = "person";
            SscmaCamera cam;
            cam.model = &model;
            cam.model_class_cnt = 1;
            cam.SetVisionWakeMode(SscmaCamera::VISION_OBJECT);

            assert(!RunObjectFrame(&cam, true, 0));
            assert(g_preconnect_calls == 1);
            assert(!cam.object_preconnect_armer_.armed);

            cam.SetVisionWakeMode(other_mode);
            cam.SetVisionWakeMode(SscmaCamera::VISION_OBJECT);
            cam.detection_state = SscmaCamera::IDLE;

            g_now_us.fetch_add(200000);
            assert(!RunObjectFrame(&cam, true, 0));
            assert(g_preconnect_calls == 2);
        }}
    }}
    {{
        // Temporary capture or PauseInference/ResumeInference must NOT reset arming:
        // a person continuously present does NOT trigger preconnect again.
        ResetGlobals();
        ModelStub model;
        model.classes[0] = "person";
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 1;
        cam.SetVisionWakeMode(SscmaCamera::VISION_OBJECT);

        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);
        assert(!cam.object_preconnect_armer_.armed);

        // Simulate photo capture completing while person stays
        cam.capture_in_progress_.store(true);
        g_now_us.fetch_add(1500000);
        cam.capture_in_progress_.store(false);
        cam.detection_state = SscmaCamera::IDLE;
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);

        // Simulate PauseInference / ResumeInference (no frames during pause)
        cam.PauseInference();
        g_now_us.fetch_add(30LL * 1000000);
        cam.ResumeInference();
        cam.detection_state = SscmaCamera::IDLE;
        assert(!RunObjectFrame(&cam, true, 0));
        assert(g_preconnect_calls == 1);
    }}
    {{
        // Concurrent SetVisionWakeMode reset request vs on_event (TSan check)
        ResetGlobals();
        ModelStub model;
        model.classes[0] = "person";
        SscmaCamera cam;
        cam.model = &model;
        cam.model_class_cnt = 1;
        std::atomic<bool> stop{{false}};
        std::thread switcher([&]() {{
            for (int i = 0; i < 200; ++i) {{
                cam.SetVisionWakeMode((i & 1) ? SscmaCamera::VISION_OBJECT : SscmaCamera::VISION_OFF);
            }}
            stop.store(true, std::memory_order_release);
        }});
        while (!stop.load(std::memory_order_acquire)) {{
            g_now_us.fetch_add(500000, std::memory_order_relaxed);
            RunObjectFrame(&cam, true, 0);
        }}
        switcher.join();
    }}

    // 4. Face path: rising edge once, stay past 30s no retrigger, single miss debounced,
    //    gone >= kFaceGoneDebounceUs then return retriggers, reverse-lock proves state_mutex_ NOT held
    {{
        ResetGlobals();
        SscmaCamera cam;
        FaceRecognition rec;
        bool reverse_lock_verified = false;
        g_on_preconnect = [&]() {{
            // Would deadlock immediately if NotifyFacePresent held state_mutex_
            assert(rec.IsEnabled());
            assert(!rec.IsInCooldown());
            std::unique_lock<std::mutex> lk(rec.state_mutex_, std::try_to_lock);
            assert(lk.owns_lock());
            reverse_lock_verified = true;
        }};

        // Arrival -> triggers once and proves state_mutex_ is unlocked
        RunFaceFrame(&cam, rec, 1);
        assert(g_preconnect_calls == 1);
        assert(reverse_lock_verified);
        assert(g_drop_events_calls == 0);

        // Continuous presence past 30s recycle interval -> NO retrigger
        for (int i = 0; i < 40; ++i) {{
            g_now_us.fetch_add(1000000);  // 1s apart (< 2s debounce)
            RunFaceFrame(&cam, rec, 1);
        }}
        assert(g_preconnect_calls == 1);

        // Single missed frame -> NO retrigger
        g_now_us.fetch_add(100000);
        RunFaceFrame(&cam, rec, 0);
        g_now_us.fetch_add(100000);
        RunFaceFrame(&cam, rec, 1);
        assert(g_preconnect_calls == 1);

        // Absent just short of debounce -> NO retrigger
        g_now_us.fetch_add(watcher_preconnect::kFaceGoneDebounceUs - 1);
        RunFaceFrame(&cam, rec, 0);
        RunFaceFrame(&cam, rec, 1);
        assert(g_preconnect_calls == 1);

        // Absent for full debounce -> clears presence; return -> retriggers once
        g_now_us.fetch_add(watcher_preconnect::kFaceGoneDebounceUs);
        RunFaceFrame(&cam, rec, 0);
        assert(!rec.face_presence_.present);
        g_now_us.fetch_add(100000);
        RunFaceFrame(&cam, rec, 1);
        assert(g_preconnect_calls == 2);

        // Silent gap >= debounce with no NotifyNoFace -> next arrival counts as new rising edge
        g_now_us.fetch_add(watcher_preconnect::kFaceGoneDebounceUs);
        RunFaceFrame(&cam, rec, 1);
        assert(g_preconnect_calls == 3);
    }}

    // 5. Face path gating: disabled, COOLDOWN, non-Idle, single_shot, capture, paused, mode off, low SRAM
    {{
        auto check_face_blocked = [&](auto mutate) {{
            ResetGlobals();
            SscmaCamera cam;
            FaceRecognition rec;
            mutate(cam, rec);
            RunFaceFrame(&cam, rec, 1);
            assert(g_preconnect_calls == 0);
        }};

        check_face_blocked([](SscmaCamera&, FaceRecognition& r) {{ r.enabled_ = false; }});
        check_face_blocked([](SscmaCamera&, FaceRecognition& r) {{ r.state_ = FaceDetectionState::COOLDOWN; }});
        check_face_blocked([](SscmaCamera&, FaceRecognition&) {{
            Application::GetInstance().state.store(kDeviceStateListening);
        }});
        check_face_blocked([](SscmaCamera&, FaceRecognition&) {{
            Application::GetInstance().state.store(kDeviceStateSpeaking);
        }});
        check_face_blocked([](SscmaCamera& c, FaceRecognition&) {{ c.single_shot_pending_.store(true); }});
        check_face_blocked([](SscmaCamera& c, FaceRecognition&) {{ c.capture_in_progress_.store(true); }});
        check_face_blocked([](SscmaCamera& c, FaceRecognition&) {{ c.inference_paused_.store(true); }});
        check_face_blocked([](SscmaCamera& c, FaceRecognition&) {{ c.face_recognition_en_.store(false); }});
        check_face_blocked([](SscmaCamera&, FaceRecognition&) {{
            g_free_internal_sram.store(23 * 1024);
        }});
        {{
            int skip_logs = 0;
            for (const auto& line : g_info_logs) {{
                if (line.find("Skip face preconnect: low internal SRAM") != std::string::npos) {{
                    assert(line.find("23552") != std::string::npos);
                    assert(line.find("24576") != std::string::npos);
                    ++skip_logs;
                }}
            }}
            assert(skip_logs == 1);
        }}

        ResetGlobals();
        SscmaCamera cam;
        FaceRecognition rec;
        g_free_internal_sram.store(24 * 1024);
        RunFaceFrame(&cam, rec, 1);
        assert(g_preconnect_calls == 1);
        for (const auto& line : g_info_logs) {{
            assert(line.find("Skip face preconnect") == std::string::npos);
        }}
    }}

    // 6. Multi-threaded TSan stress on FaceRecognition + reverse-lock callback
    {{
        ResetGlobals();
        SscmaCamera cam;
        FaceRecognition rec;
        g_on_preconnect = [&]() {{
            (void)rec.IsEnabled();
            (void)rec.IsInCooldown();
        }};
        std::atomic<bool> stop{{false}};
        std::thread reader([&]() {{
            while (!stop.load(std::memory_order_relaxed)) {{
                (void)rec.IsEnabled();
                (void)rec.IsInCooldown();
            }}
        }});
        std::thread ticker([&]() {{
            for (int i = 0; i < 500; ++i) {{
                g_now_us.fetch_add(500000, std::memory_order_relaxed);
                RunFaceFrame(&cam, rec, (i % 6 == 0) ? 0 : 1);
            }}
            stop.store(true, std::memory_order_relaxed);
        }});
        ticker.join();
        reader.join();
        assert(g_preconnect_calls >= 1);
    }}

    std::puts("PRECONNECT_OK");
    return 0;
}}
"""


def build_watchdog_driver() -> str:
    _, _, _, cam_cc = load_watcher_sources()
    watchdog_block = extract_block(cam_cc, "if (listening_since > 0 && !listening_check_pending)")
    # Confirm 60s/70s watchdog constants are untouched
    assert "const int64_t kVoiceBusyTimeoutUs = 60 * 1000000LL;" in cam_cc
    assert "const int64_t kVoiceBusyForceIdleUs = 70 * 1000000LL;" in cam_cc

    return f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <functional>
#include <thread>

#define TAG "WatchdogTest"
#define ESP_LOGW(...) ((void)0)

enum DeviceState {{ kDeviceStateIdle = 0, kDeviceStateListening = 1 }};

static std::atomic<int64_t> g_now_us{{0}};
static int64_t esp_timer_get_time() {{ return g_now_us.load(std::memory_order_relaxed); }}

struct AudioStub {{
    std::atomic<bool> playback_idle{{true}};
    std::atomic<bool> voice_detected{{false}};
    bool IsPlaybackIdle() const {{ return playback_idle.load(std::memory_order_acquire); }}
    bool IsVoiceDetected() const {{ return voice_detected.load(std::memory_order_acquire); }}
}};

struct McpServer {{
    std::atomic<bool> async_in_flight{{false}};
    static McpServer& GetInstance() {{
        static McpServer s;
        return s;
    }}
    bool HasAsyncToolInFlight() const {{ return async_in_flight.load(std::memory_order_acquire); }}
}};

struct Application {{
    std::atomic<DeviceState> state{{kDeviceStateListening}};
    AudioStub audio;
    std::function<void()> scheduled;
    int toggle_calls = 0;

    static Application& GetInstance() {{
        static Application app;
        return app;
    }}
    DeviceState GetDeviceState() const {{ return state.load(std::memory_order_acquire); }}
    AudioStub& GetAudioService() {{ return audio; }}
    void Schedule(std::function<void()> fn) {{ scheduled = std::move(fn); }}
    void RunScheduled() {{
        auto fn = std::move(scheduled);
        scheduled = nullptr;
        if (fn) fn();
    }}
    void ToggleChatState() {{ ++toggle_calls; }}
}};

static void StepWatchdog(int64_t& listening_since,
                         std::atomic<bool>& listening_check_pending,
                         std::atomic<bool>& listening_active) {{
    const int64_t kListeningSilenceTimeoutUs = 8 * 1000000LL;
    {watchdog_block}
}}

int main() {{
    auto& app = Application::GetInstance();
    auto& mcp = McpServer::GetInstance();

    // Case 1: async tool in flight keeps resetting listening_since beyond 8s
    {{
        app.state.store(kDeviceStateListening);
        app.audio.playback_idle.store(true);
        app.audio.voice_detected.store(false);
        app.toggle_calls = 0;
        app.scheduled = nullptr;
        mcp.async_in_flight.store(true);

        int64_t listening_since = 1000000;
        std::atomic<bool> pending{{false}};
        std::atomic<bool> active{{false}};

        g_now_us.store(15000000);  // 14s elapsed
        StepWatchdog(listening_since, pending, active);
        assert(listening_since == 15000000);
        assert(!pending.load());
        assert(!app.scheduled);
        assert(app.toggle_calls == 0);

        // Tool finishes -> timer counts from 15s, does not expire at 22s, expires at 24s
        mcp.async_in_flight.store(false);
        g_now_us.store(22000000);  // 7s after reset
        StepWatchdog(listening_since, pending, active);
        assert(!pending.load());
        assert(!app.scheduled);

        g_now_us.store(24000000);  // 9s after reset
        StepWatchdog(listening_since, pending, active);
        assert(pending.load());
        assert(app.scheduled);
        app.RunScheduled();
        assert(app.toggle_calls == 1);
    }}

    // Case 2: async tool starts AFTER lambda is queued -> lambda must NOT close session
    {{
        app.state.store(kDeviceStateListening);
        app.audio.playback_idle.store(true);
        app.audio.voice_detected.store(false);
        app.toggle_calls = 0;
        app.scheduled = nullptr;
        mcp.async_in_flight.store(false);

        int64_t listening_since = 1000000;
        std::atomic<bool> pending{{false}};
        std::atomic<bool> active{{false}};

        g_now_us.store(10000000);  // 9s elapsed -> queues check lambda
        StepWatchdog(listening_since, pending, active);
        assert(pending.load());
        assert(app.scheduled);

        // Async tool starts before main loop runs the queued lambda
        mcp.async_in_flight.store(true);
        app.RunScheduled();
        assert(app.toggle_calls == 0);
        assert(!pending.load());
        assert(active.load());

        // Next camera tick consumes active and resets listening_since
        g_now_us.store(12000000);
        StepWatchdog(listening_since, pending, active);
        assert(listening_since == 12000000);
        assert(!active.load());

        // After async tool ends, 9s of silence closes session
        mcp.async_in_flight.store(false);
        app.scheduled = nullptr;
        g_now_us.store(22000000);
        StepWatchdog(listening_since, pending, active);
        assert(app.scheduled);
        app.RunScheduled();
        assert(app.toggle_calls == 1);
    }}

    // Case 3: concurrent toggle of async_in_flight (TSan check)
    {{
        app.state.store(kDeviceStateListening);
        app.toggle_calls = 0;
        app.scheduled = nullptr;
        int64_t listening_since = 1000000;
        std::atomic<bool> pending{{false}};
        std::atomic<bool> active{{false}};
        std::atomic<bool> stop{{false}};
        std::thread worker([&]() {{
            for (int i = 0; i < 2000; ++i) {{
                mcp.async_in_flight.store((i & 1) == 0, std::memory_order_release);
            }}
            stop.store(true, std::memory_order_release);
        }});
        while (!stop.load(std::memory_order_acquire)) {{
            g_now_us.fetch_add(1000000, std::memory_order_relaxed);
            StepWatchdog(listening_since, pending, active);
            app.RunScheduled();
        }}
        worker.join();
        app.scheduled = nullptr;
    }}

    std::puts("WATCHDOG_OK");
    return 0;
}}
"""


def build_camera_async_driver() -> str:
    face_h, _, cam_h, cam_cc = load_watcher_sources()
    policy = extract_between(
        face_h,
        "// === BEGIN WATCHER PRECONNECT POLICY (ESP-IDF independent) ===",
        "// === END WATCHER PRECONNECT POLICY ===",
    )
    assert "bool SupportsBackgroundCapture() const override { return true; }" in cam_h

    set_explain_url = extract_block(cam_cc, "void SscmaCamera::SetExplainUrl(")
    capture = extract_block(cam_cc, "bool SscmaCamera::Capture()")
    capture_jpeg_locked = extract_block(cam_cc, "int SscmaCamera::CaptureJpegLocked(")
    capture_impl = extract_block(cam_cc, "bool SscmaCamera::CaptureImpl(")
    explain_short = extract_block(cam_cc, "std::expected<std::string, std::string> SscmaCamera::Explain(const std::string& question)")
    explain_full = extract_block(
        cam_cc,
        "std::expected<std::string, std::string> SscmaCamera::Explain(const std::string& question,\n",
    )

    # Extract real self.face.identify registration snippet
    reg_start = cam_cc.index("auto identify_tool = std::make_unique<McpTool>(")
    reg_end = cam_cc.index("mcp_server.AddTool(std::move(identify_tool));", reg_start) + len(
        "mcp_server.AddTool(std::move(identify_tool));"
    )
    identify_reg = cam_cc[reg_start:reg_end]

    stubs = build_common_stubs(policy)
    return f"""
{stubs}

struct JpegData {{
    uint8_t* buf = nullptr;
    size_t len = 0;
}};

struct SscmaData {{
    uint8_t* img = nullptr;
    size_t len = 0;
}};

struct lv_img_header_t {{ uint16_t w = 640, h = 480; }};
struct lv_img_dsc_t {{ lv_img_header_t header; uint8_t* data = nullptr; size_t data_size = 0; }};
struct jpeg_dec_io_t {{ uint8_t* inbuf = nullptr; int inbuf_len = 0; int inbuf_remain = 0; unsigned char* outbuf = nullptr; }};
struct jpeg_dec_header_info_t {{ uint16_t width = 0, height = 0; }};
using jpeg_dec_handle_t = void*;
using sscma_client_handle_t = void*;
using QueueHandle_t = void*;

struct ErrorMsg {{
    std::string msg;
    const std::string& ToString() const {{ return msg; }}
}};

struct FakeHttp {{
    bool open_ok = true;
    int fail_write_at = -1;
    int write_calls = 0;
    bool status_ok = true;
    int status_code = 200;
    std::string response = "{{\\"ok\\":true}}";
    std::vector<uint8_t> uploaded_body;
    std::function<void(int)> on_write;
    std::function<void()> on_open;

    void SetHeader(const std::string&, const std::string&) {{}}
    std::expected<void, ErrorMsg> Open(const std::string&, const std::string&) {{
        if (on_open) on_open();
        if (!open_ok) return std::unexpected(ErrorMsg{{"open failed"}});
        return {{}};
    }}
    std::expected<void, ErrorMsg> Write(const char* data, size_t size) {{
        int idx = write_calls++;
        if (on_write) on_write(idx);
        if (fail_write_at >= 0 && idx == fail_write_at) {{
            return std::unexpected(ErrorMsg{{"write failed"}});
        }}
        if (size > 0 && data != nullptr) {{
            uploaded_body.insert(uploaded_body.end(),
                                 reinterpret_cast<const uint8_t*>(data),
                                 reinterpret_cast<const uint8_t*>(data) + size);
        }}
        return {{}};
    }}
    std::expected<int, ErrorMsg> GetStatusCode() {{
        if (!status_ok) return std::unexpected(ErrorMsg{{"status failed"}});
        return status_code;
    }}
    std::string ReadAll() {{ return response; }}
    void Close() {{}}
}};

static std::mutex g_http_mutex;
static std::shared_ptr<FakeHttp> g_next_http;
static bool g_always_fresh_http = false;
static std::atomic<bool> g_network_available{{true}};
static std::atomic<bool> g_create_http_ok{{true}};
static std::mutex g_queue_mutex;
static std::vector<SscmaData> g_queue;

struct NetworkStub {{
    std::shared_ptr<FakeHttp> CreateHttp(int) {{
        if (!g_create_http_ok.load(std::memory_order_acquire)) return nullptr;
        if (g_always_fresh_http) return std::make_shared<FakeHttp>();
        std::lock_guard<std::mutex> lk(g_http_mutex);
        return g_next_http;
    }}
}};

struct Board {{
    NetworkStub network;
    static Board& GetInstance() {{
        static Board b;
        return b;
    }}
    NetworkStub* GetNetwork() {{
        return g_network_available.load(std::memory_order_acquire) ? &network : nullptr;
    }}
    std::string GetUuid() const {{ return "uuid-test"; }}
}};

struct SystemInfo {{
    static std::string GetMacAddress() {{ return "00:11:22:33:44:55"; }}
}};

struct RemoteDisplay {{
    static RemoteDisplay* GetInstance() {{
        static RemoteDisplay r;
        return &r;
    }}
    bool IsRunning() const {{ return false; }}
    void SendPreviewImage(const uint8_t*, size_t) {{}}
}};

struct TaskPriorityReset {{
    explicit TaskPriorityReset(int) {{}}
}};

static void vTaskDelay(int) {{}}
static int sscma_client_break(sscma_client_handle_t) {{ return 0; }}
static int sscma_client_set_sensor(sscma_client_handle_t, int, int, bool) {{ return 0; }}
static int sscma_client_sample(sscma_client_handle_t, int) {{ return 0; }}
static int xQueueReceive(QueueHandle_t, SscmaData* out, int timeout_ticks) {{
    if (timeout_ticks == 0) {{
        // Stale-frame drain runs before sscma_client_sample() in CaptureImpl;
        // do not consume the freshly staged frame that stands in for sample output.
        return 0;
    }}
    std::lock_guard<std::mutex> lk(g_queue_mutex);
    if (g_queue.empty()) return 0;
    *out = g_queue.back();
    g_queue.pop_back();
    return pdPASS;
}}
static void PushFakeFrame(const std::vector<uint8_t>& bytes) {{
    auto* p = static_cast<uint8_t*>(heap_caps_malloc(bytes.size(), MALLOC_CAP_SPIRAM));
    assert(p != nullptr);
    std::memcpy(p, bytes.data(), bytes.size());
    std::lock_guard<std::mutex> lk(g_queue_mutex);
    g_queue.push_back(SscmaData{{p, bytes.size()}});
}}
static int mbedtls_base64_decode(uint8_t* dst, size_t dlen, size_t* olen,
                                 const uint8_t* src, size_t slen) {{
    if (slen == 0 || slen > dlen) return -1;
    std::memcpy(dst, src, slen);
    *olen = slen;
    return 0;
}}
static void* jpeg_calloc_align(size_t, size_t) {{ return nullptr; }}
static int jpeg_dec_parse_header(jpeg_dec_handle_t, jpeg_dec_io_t*, jpeg_dec_header_info_t*) {{ return -1; }}
static int jpeg_dec_process(jpeg_dec_handle_t, jpeg_dec_io_t*) {{ return -1; }}

namespace FaceRecognition {{
struct SpeakerIdentity {{
    bool valid = false;
    std::string name;
    int subject_id = 0;
    float similarity = 0.0f;
}};
}}

struct PropertyList {{}};
using ReturnValue = std::string;

struct McpTool {{
    std::string name;
    std::string desc;
    bool user_only = false;
    bool async = false;
    std::function<ReturnValue(const PropertyList&)> cb;
    McpTool(std::string n, std::string d, PropertyList,
            std::function<ReturnValue(const PropertyList&)> c)
        : name(std::move(n)), desc(std::move(d)), cb(std::move(c)) {{}}
    void set_user_only(bool v) {{ user_only = v; }}
    void set_async(bool v) {{ async = v; }}
}};

struct McpServerStub {{
    bool saw_user_only_at_add = false;
    bool saw_async_at_add = false;
    std::unique_ptr<McpTool> added;
    void AddTool(std::unique_ptr<McpTool> tool) {{
        saw_user_only_at_add = tool->user_only;
        saw_async_at_add = tool->async;
        added = std::move(tool);
    }}
}};

class Camera {{
public:
    virtual ~Camera() = default;
    virtual bool SupportsBackgroundCapture() const {{ return false; }}
}};

class SscmaCamera : public Camera {{
public:
    enum class IdentifyStatus {{ kOk, kBusy, kBlocked }};

    std::string explain_url_;
    std::string explain_token_;
    mutable std::mutex explain_config_mutex_;
    sscma_client_handle_t sscma_client_handle_ = reinterpret_cast<void*>(0x1234);
    QueueHandle_t sscma_data_queue_ = reinterpret_cast<void*>(0x5678);
    JpegData jpeg_data_;
    mutable std::mutex jpeg_data_mutex_;
    jpeg_dec_handle_t jpeg_dec_ = nullptr;
    jpeg_dec_io_t* jpeg_io_ = nullptr;
    jpeg_dec_header_info_t* jpeg_out_ = nullptr;
    lv_img_dsc_t preview_image_;
    std::mutex sscma_mutex_;
    std::mutex identify_op_mutex_;
    std::atomic<bool> capture_in_progress_{{false}};
    std::atomic<int64_t> capture_started_at_{{0}};
    std::atomic<bool> himax_face_warm_{{false}};
    std::string last_direct_url;
    std::string last_direct_token;

    SscmaCamera() {{
        jpeg_data_.buf = static_cast<uint8_t*>(heap_caps_malloc(IMG_JPEG_BUF_SIZE, MALLOC_CAP_SPIRAM));
        jpeg_data_.len = 0;
    }}
    ~SscmaCamera() override {{
        heap_caps_free(jpeg_data_.buf);
    }}

    bool SupportsBackgroundCapture() const override {{ return true; }}
    void SetExplainUrl(const std::string& url, const std::string& token);
    bool Capture();
    int CaptureJpegLocked(bool (*sink)(void*, const uint8_t*, size_t), void* ctx);
    bool CaptureImpl(bool drive_preview);
    std::expected<std::string, std::string> Explain(const std::string& question);
    std::expected<std::string, std::string> Explain(const std::string& question,
                                                    const std::string& url,
                                                    const std::string& token);
    const char* FaceEmbedBlockReason() const {{ return nullptr; }}
    void MarshalPreviewFrame(const uint8_t*, uint16_t, uint16_t) {{}}

    FaceRecognition::SpeakerIdentity IdentifyOnce(bool, IdentifyStatus* st, const char** reason) {{
        if (st) *st = IdentifyStatus::kOk;
        if (reason) *reason = nullptr;
        return FaceRecognition::SpeakerIdentity{{true, "alice", 7, 0.91f}};
    }}

    void RegisterIdentifyTool(McpServerStub& mcp_server) {{
        {identify_reg}
    }}
}};

{set_explain_url}
{capture}
{capture_jpeg_locked}
{capture_impl}
{explain_short}
{explain_full}

static bool CaptureSink(void* ctx, const uint8_t* buf, size_t len) {{
    auto* out = static_cast<std::vector<uint8_t>*>(ctx);
    out->assign(buf, buf + len);
    return true;
}}

int main() {{
    // 1. SupportsBackgroundCapture() returns true through base Camera interface
    {{
        SscmaCamera cam;
        Camera* base = &cam;
        assert(base->SupportsBackgroundCapture());
    }}

    // 2. self.face.identify registered with set_user_only(true) + set_async(true) BEFORE AddTool
    {{
        SscmaCamera cam;
        McpServerStub server;
        cam.RegisterIdentifyTool(server);
        assert(server.added != nullptr);
        assert(server.added->name == "self.face.identify");
        assert(server.saw_user_only_at_add);
        assert(server.saw_async_at_add);
        std::string res = server.added->cb(PropertyList{{}});
        assert(res.find("\\"valid\\":true") != std::string::npos);
        assert(res.find("\\"name\\":\\"alice\\"") != std::string::npos);
        assert(res.find("\\"subject_id\\":7") != std::string::npos);
    }}

    // 3. Capture() returns false when identify_op_mutex_ is held; CaptureJpegLocked does not self-lock
    {{
        SscmaCamera cam;
        {{
            std::lock_guard<std::mutex> held(cam.identify_op_mutex_);
            assert(!cam.Capture());
        }}
        size_t allocs_before = g_live_allocs.load();
        std::vector<uint8_t> frame = {{'A', 'B', 'C', 'D', 'E', 'F'}};
        PushFakeFrame(frame);
        std::vector<uint8_t> received;
        int rc = cam.CaptureJpegLocked(CaptureSink, &received);
        assert(rc == 200);
        assert(received == frame);
        assert(!cam.capture_in_progress_.load());
        assert(cam.capture_started_at_.load() == 0);
        assert(g_live_allocs.load() == allocs_before);

        // Capture() succeeds when lock is free and populates jpeg_data_
        std::vector<uint8_t> frame2 = {{'1', '2', '3', '4'}};
        PushFakeFrame(frame2);
        assert(cam.Capture());
        assert(cam.jpeg_data_.len == frame2.size());
        assert(std::memcmp(cam.jpeg_data_.buf, frame2.data(), frame2.size()) == 0);
    }}

    // 4. Explain uploads an independent copy: overwriting jpeg_data_ during Write does not corrupt upload,
    //    and jpeg_data_mutex_ is NOT held across Open/Write.
    {{
        SscmaCamera cam;
        const std::vector<uint8_t> orig(128, 0xA5);
        const std::vector<uint8_t> next(64, 0xB6);
        PushFakeFrame(orig);
        assert(cam.Capture());
        cam.SetExplainUrl("http://example.invalid/explain", "tok");

        auto http = std::make_shared<FakeHttp>();
        http->on_open = [&]() {{
            // Must NOT hold jpeg_data_mutex_ or explain_config_mutex_ across network I/O
            std::unique_lock<std::mutex> jl(cam.jpeg_data_mutex_, std::try_to_lock);
            assert(jl.owns_lock());
            std::unique_lock<std::mutex> el(cam.explain_config_mutex_, std::try_to_lock);
            assert(el.owns_lock());
        }};
        http->on_write = [&](int idx) {{
            if (idx == 2) {{
                // Overwrite jpeg_data_ via real Capture() while Explain is uploading chunk 2 (JPEG body)
                PushFakeFrame(next);
                assert(cam.Capture());
            }}
        }};
        g_next_http = http;
        size_t allocs_before = g_live_allocs.load();
        auto r = cam.Explain("what is this?");
        assert(r.has_value());
        assert(g_live_allocs.load() == allocs_before);

        // Uploaded payload must contain all 128 0xA5 bytes and ZERO 0xB6 bytes
        std::string body(reinterpret_cast<const char*>(http->uploaded_body.data()),
                         http->uploaded_body.size());
        assert(body.find(std::string(orig.size(), static_cast<char>(0xA5))) != std::string::npos);
        assert(body.find(static_cast<char>(0xB6)) == std::string::npos);
    }}

    // 5. All Explain failure paths release the JPEG copy (zero leak)
    {{
        SscmaCamera cam;
        cam.SetExplainUrl("http://example.invalid/explain", "tok");
        const std::vector<uint8_t> orig(32, 'Z');

        // Empty URL
        size_t baseline = g_live_allocs.load();
        assert(!cam.Explain("q", "", "t").has_value());
        assert(g_live_allocs.load() == baseline);

        // No network
        g_network_available = false;
        assert(!cam.Explain("q").has_value());
        assert(g_live_allocs.load() == baseline);
        g_network_available = true;

        // CreateHttp fails
        g_create_http_ok = false;
        assert(!cam.Explain("q").has_value());
        assert(g_live_allocs.load() == baseline);
        g_create_http_ok = true;

        // Empty jpeg_data_
        g_next_http = std::make_shared<FakeHttp>();
        assert(!cam.Explain("q").has_value());
        assert(g_live_allocs.load() == baseline);

        // Populate jpeg_data_
        PushFakeFrame(orig);
        assert(cam.Capture());
        baseline = g_live_allocs.load();

        // OOM during PSRAM copy
        g_malloc_calls.store(0);
        g_fail_malloc_after.store(0);
        assert(!cam.Explain("q").has_value());
        assert(g_live_allocs.load() == baseline);
        g_fail_malloc_after.store(-1);

        // Open fails
        g_next_http = std::make_shared<FakeHttp>();
        g_next_http->open_ok = false;
        assert(!cam.Explain("q").has_value());
        assert(g_live_allocs.load() == baseline);

        // Each Write() fails
        for (int fail_idx = 0; fail_idx < 5; ++fail_idx) {{
            g_next_http = std::make_shared<FakeHttp>();
            g_next_http->fail_write_at = fail_idx;
            assert(!cam.Explain("q").has_value());
            assert(g_live_allocs.load() == baseline);
        }}

        // GetStatusCode fails
        g_next_http = std::make_shared<FakeHttp>();
        g_next_http->status_ok = false;
        assert(!cam.Explain("q").has_value());
        assert(g_live_allocs.load() == baseline);

        // Non-200 status
        g_next_http = std::make_shared<FakeHttp>();
        g_next_http->status_code = 500;
        assert(!cam.Explain("q").has_value());
        assert(g_live_allocs.load() == baseline);
    }}

    // 6. TSan stress: concurrent Capture() + CaptureJpegLocked() + SetExplainUrl() + Explain()
    {{
        SscmaCamera cam;
        const std::vector<uint8_t> init(32, 'A');
        PushFakeFrame(init);
        assert(cam.Capture());
        cam.SetExplainUrl("http://example.invalid/explain", "tok-0");
        g_always_fresh_http = true;
        {{
            std::lock_guard<std::mutex> lk(g_http_mutex);
            g_next_http.reset();
        }}

        std::atomic<bool> stop{{false}};
        std::thread writer([&]() {{
            for (int i = 0; i < 300; ++i) {{
                std::vector<uint8_t> f(32 + (i % 16), static_cast<uint8_t>('A' + (i % 26)));
                PushFakeFrame(f);
                (void)cam.Capture();
            }}
            stop.store(true, std::memory_order_release);
        }});
        std::thread http_pull([&]() {{
            while (!stop.load(std::memory_order_acquire)) {{
                std::vector<uint8_t> out;
                (void)cam.CaptureJpegLocked(CaptureSink, &out);
            }}
        }});
        std::thread cfg_writer([&]() {{
            int i = 0;
            while (!stop.load(std::memory_order_acquire)) {{
                cam.SetExplainUrl("http://example.invalid/" + std::to_string(i),
                                  "tok-" + std::to_string(i));
                ++i;
            }}
        }});
        std::thread explainer([&]() {{
            while (!stop.load(std::memory_order_acquire)) {{
                (void)cam.Explain("q");
            }}
        }});
        writer.join();
        http_pull.join();
        cfg_writer.join();
        explainer.join();
        g_always_fresh_http = false;
        // Free fake frames left queued when Capture() returned false under try_lock contention.
        {{
            std::lock_guard<std::mutex> lk(g_queue_mutex);
            for (auto& item : g_queue) {{
                heap_caps_free(item.img);
            }}
            g_queue.clear();
        }}
    }}

    assert(g_live_allocs.load() == 0);
    std::puts("CAMERA_ASYNC_OK");
    return 0;
}}
"""


class WatcherPreconnectAsyncTests(unittest.TestCase):
    def test_preconnect_policy_and_edges_asan_ubsan(self):
        compile_and_run(
            self,
            build_preconnect_driver(),
            extra_flags=("-fsanitize=address,undefined", "-fno-sanitize-recover=undefined"),
            env_overrides={"ASAN_OPTIONS": "detect_leaks=1"},
        )

    def test_listening_watchdog_asan_ubsan(self):
        compile_and_run(
            self,
            build_watchdog_driver(),
            extra_flags=("-fsanitize=address,undefined", "-fno-sanitize-recover=undefined"),
            env_overrides={"ASAN_OPTIONS": "detect_leaks=1"},
        )

    def test_camera_async_capture_explain_asan_ubsan(self):
        compile_and_run(
            self,
            build_camera_async_driver(),
            extra_flags=("-fsanitize=address,undefined", "-fno-sanitize-recover=undefined"),
            env_overrides={"ASAN_OPTIONS": "detect_leaks=1"},
        )

    def test_concurrency_tsan(self):
        tsan_flags = ("-fsanitize=thread",)
        compile_and_run(self, build_preconnect_driver(), extra_flags=tsan_flags)
        compile_and_run(self, build_watchdog_driver(), extra_flags=tsan_flags)
        compile_and_run(self, build_camera_async_driver(), extra_flags=tsan_flags)


if __name__ == "__main__":
    unittest.main()
