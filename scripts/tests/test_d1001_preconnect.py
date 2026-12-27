"""Host-side C++23 unit tests compiling real D1001 production code for:
1. FacePreconnectGate edge/mode/state gating (ASan + UBSan)
2. Full FaceService::WatchLoop() driven with stubs covering all 4 modes,
   edge-only preconnect, leave-and-return, kValidating/kCooldown suppression,
   mode-off/non-idle races during DetectFaceLocal(), preconnect-before-RecognizeOnce
   ordering in modes 2/3, and unchanged confirm/cooldown/wake timing (ASan + UBSan)
3. FaceService::RegisterMcpTools() async flag and contract for self.face.verify
4. D1001Camera::SupportsBackgroundCapture(), CaptureRaw() preview restoration,
   and concurrent SetExplainUrl()/Explain() safety under TSan (and non-blocking
   with respect to capture_mutex_)
5. FaceService::RecognizeOnce()/StatusJson() consistency under TSan
"""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
D1001_DIR = ROOT / 'main/boards/seeed-studio/reterminal-d1001'


def extract_block(text, marker):
    """Extract one braced C++ block starting at marker."""
    start = text.index(marker)
    depth = 0
    for i in range(text.index('{', start), len(text)):
        if text[i] == '{':
            depth += 1
        elif text[i] == '}':
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise ValueError(f'Unclosed block: {marker}')


def extract_statement(text, marker, end_char=';'):
    """Extract text from marker through the first matching end_char."""
    start = text.index(marker)
    end = text.index(end_char, start)
    return text[start:end + 1]


def find_cxx():
    compiler = shlex.split(os.environ.get('CXX', 'g++'))
    if not compiler or shutil.which(compiler[0]) is None:
        compiler = ['c++']
    if shutil.which(compiler[0]) is None:
        return None
    return compiler


def compile_and_run(test_case, code, sanitizers=('address', 'undefined'), extra_flags=()):
    compiler = find_cxx()
    if compiler is None:
        test_case.skipTest('requires a host C++23 compiler (g++ or c++)')
    san_flags = [f'-fsanitize={",".join(sanitizers)}']
    if 'undefined' in sanitizers:
        san_flags.append('-fno-sanitize-recover=undefined')
    with tempfile.TemporaryDirectory() as directory:
        src = Path(directory) / 'test.cc'
        exe = Path(directory) / 'test_bin'
        src.write_text(code, encoding='utf8')
        compiled = subprocess.run(
            [
                *compiler,
                '-std=c++23',
                '-O1',
                '-g',
                '-pthread',
                *san_flags,
                *extra_flags,
                str(src),
                '-o',
                str(exe),
            ],
            capture_output=True,
            text=True,
        )
        test_case.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
        env = os.environ.copy()
        env.setdefault('ASAN_OPTIONS', 'detect_leaks=1:abort_on_error=1')
        env.setdefault('UBSAN_OPTIONS', 'print_stacktrace=1:halt_on_error=1')
        env.setdefault('TSAN_OPTIONS', 'halt_on_error=1:second_deadlock_stack=1')
        result = subprocess.run([str(exe)], capture_output=True, text=True, env=env)
        test_case.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class D1001PreconnectAndAsyncTests(unittest.TestCase):
    def test_face_preconnect_gate_unit(self):
        face_h = (D1001_DIR / 'face_service.h').read_text(encoding='utf8')
        gate_class = extract_block(face_h, 'class FacePreconnectGate') + ';'

        code = f"""
#include <cassert>
#include <cstdint>
#include <initializer_list>

{gate_class}

int main() {{
    constexpr int64_t kS = 1'000'000LL;

    // Mode 0 never triggers and resets debounce state.
    {{
        FacePreconnectGate gate;
        assert(!gate.ShouldPreconnect(false, 0, true, true, 1 * kS));
        assert(!gate.ShouldPreconnect(true, 0, true, true, 2 * kS));
        assert(!gate.ShouldPreconnect(true, 0, true, true, 3 * kS));
        // First face after mode 0 triggers immediately.
        assert(gate.ShouldPreconnect(true, 1, true, true, 4 * kS));
        // Same person stays -> never re-triggers.
        assert(!gate.ShouldPreconnect(true, 1, true, true, 10 * kS));
        assert(!gate.ShouldPreconnect(true, 1, true, true, 60 * kS));
        // Turn mode off while face is still present -> resets gate.
        assert(!gate.ShouldPreconnect(true, 0, true, true, 61 * kS));
        // Re-enable mode while face is present -> triggers immediately.
        assert(gate.ShouldPreconnect(true, 2, true, true, 62 * kS));
    }}

    // Modes 1, 2, 3 trigger once on arrival; re-arm only after >=2 absent
    // detections AND >=10s since last seen.
    for (int mode : {{1, 2, 3}}) {{
        FacePreconnectGate gate;
        assert(!gate.ShouldPreconnect(false, mode, true, true, 0 * kS));
        assert(gate.ShouldPreconnect(true, mode, true, true, 10 * kS));
        for (int i = 1; i <= 20; ++i) {{
            assert(!gate.ShouldPreconnect(true, mode, true, true, (10 + i * 5) * kS));
        }}
        // Single miss even after >10s does NOT re-arm.
        assert(!gate.ShouldPreconnect(false, mode, true, true, 125 * kS));
        assert(!gate.ShouldPreconnect(true, mode, true, true, 130 * kS));
        // 2 consecutive misses within <10s do NOT re-arm.
        assert(!gate.ShouldPreconnect(false, mode, true, true, 131 * kS));
        assert(!gate.ShouldPreconnect(false, mode, true, true, 139 * kS));
        assert(!gate.ShouldPreconnect(true, mode, true, true, 140 * kS));
        // 2 consecutive misses AND >=10s since last seen (140s -> 150s) DOES re-arm.
        assert(!gate.ShouldPreconnect(false, mode, true, true, 145 * kS));
        assert(!gate.ShouldPreconnect(false, mode, true, true, 150 * kS));
        assert(gate.ShouldPreconnect(true, mode, true, true, 155 * kS));
        assert(!gate.ShouldPreconnect(true, mode, true, true, 160 * kS));
    }}

    // Non-idle device or non-kIdle detect state suppresses preconnect and disarms.
    {{
        FacePreconnectGate gate;
        assert(!gate.ShouldPreconnect(true, 2, false, true, 10 * kS));
        // Still same person when device becomes idle again -> no spurious edge.
        assert(!gate.ShouldPreconnect(true, 2, true, true, 15 * kS));
        // Leaves (both conditions met) while detect state is non-kIdle -> re-arms,
        // then arrival during non-kIdle is suppressed and disarms again.
        assert(!gate.ShouldPreconnect(false, 2, true, false, 20 * kS));
        assert(!gate.ShouldPreconnect(false, 2, true, false, 25 * kS));
        assert(!gate.ShouldPreconnect(true, 2, true, false, 30 * kS));
        assert(!gate.ShouldPreconnect(true, 2, true, true, 35 * kS));
        // Explicit Reset() clears state and re-arms immediately.
        gate.Reset();
        assert(gate.ShouldPreconnect(true, 3, true, true, 36 * kS));
    }}

    // First frame already has a face -> triggers immediately.
    {{
        FacePreconnectGate gate;
        assert(gate.ShouldPreconnect(true, 2, true, true, 5 * kS));
        assert(!gate.ShouldPreconnect(true, 2, true, true, 10 * kS));
    }}
    // Timestamp starting at 0 works properly.
    {{
        FacePreconnectGate gate;
        assert(gate.ShouldPreconnect(true, 2, true, true, 0));
        assert(!gate.ShouldPreconnect(false, 2, true, true, 5 * kS));
        assert(!gate.ShouldPreconnect(false, 2, true, true, 10 * kS));
        assert(gate.ShouldPreconnect(true, 2, true, true, 15 * kS));
    }}
    return 0;
}}
"""
        compile_and_run(self, code, sanitizers=('address', 'undefined'))

    def test_watch_loop_modes_ordering_and_timing(self):
        face_h = (D1001_DIR / 'face_service.h').read_text(encoding='utf8')
        face_cc = (D1001_DIR / 'face_service.cc').read_text(encoding='utf8')
        gate_class = extract_block(face_h, 'class FacePreconnectGate') + ';'
        detect_enum = extract_statement(face_cc, 'enum class DetectState')
        truncate_fn = extract_block(face_cc, 'std::string TruncateUtf8(')
        watch_loop_fn = extract_block(face_cc, 'void FaceService::WatchLoop()')

        code = f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <functional>
#include <mutex>
#include <stdexcept>
#include <string>
#include <vector>

#define TAG "FaceServiceTest"
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGD(...) ((void)0)
#define pdMS_TO_TICKS(ms) (ms)

enum DeviceState {{ kDeviceStateIdle, kDeviceStateListening, kDeviceStateSpeaking }};

struct FaceHit {{
    std::string name;
    int score = 0;
}};

struct StopLoop {{}};

int64_t g_now_us = 10'000'000;
int64_t esp_timer_get_time() {{ return g_now_us; }}

struct TickStep {{
    int64_t advance_us = 500'000;
    bool face_present = false;
    bool recog_ok = true;
    std::vector<FaceHit> hits;
    std::function<void()> before_delay;
    std::function<void()> during_detect;
}};

std::vector<TickStep> g_script;
size_t g_script_idx = 0;
TickStep* g_current_step = nullptr;
std::vector<std::string> g_events;
std::vector<std::string> g_wakes;
std::vector<int64_t> g_wake_times_s;
int g_preconnect_count = 0;
int g_detect_count = 0;
int g_recog_count = 0;

struct Application {{
    std::atomic<DeviceState> state{{kDeviceStateIdle}};
    std::vector<std::function<void()>> scheduled;

    static Application& GetInstance() {{
        static Application app;
        return app;
    }}
    DeviceState GetDeviceState() const {{ return state.load(); }}
    void PreconnectAudioChannel() {{
        ++g_preconnect_count;
        g_events.push_back("preconnect@" + std::to_string(g_now_us / 1'000'000));
    }}
    void Schedule(std::function<void()> fn) {{
        // Run synchronously so wake assertions observe immediate state.
        fn();
    }}
    void WakeWordInvoke(const std::string& text) {{
        g_wakes.push_back(text);
        g_wake_times_s.push_back(g_now_us / 1'000'000);
        g_events.push_back("wake:" + text + "@" + std::to_string(g_now_us / 1'000'000));
    }}
}};

void vTaskDelay(int) {{
    if (g_script_idx >= g_script.size()) {{
        throw StopLoop{{}};
    }}
    g_current_step = &g_script[g_script_idx++];
    if (g_current_step->before_delay) {{
        g_current_step->before_delay();
    }}
    g_now_us += g_current_step->advance_us;
}}

{gate_class}
{detect_enum}
{truncate_fn}

class FaceService {{
public:
    std::mutex mutex_;
    std::string endpoint_ = "http://recognizer.local/verify";
    std::atomic<int> mode_{{0}};
    std::atomic<int> interval_s_{{5}};
    std::atomic<int> threshold_{{60}};
    std::atomic<int> duration_s_{{2}};
    std::atomic<int> cooldown_s_{{8}};

    bool DetectFaceLocal() {{
        ++g_detect_count;
        g_events.push_back("detect@" + std::to_string(g_now_us / 1'000'000));
        if (g_current_step && g_current_step->during_detect) {{
            g_current_step->during_detect();
        }}
        return g_current_step ? g_current_step->face_present : false;
    }}

    bool RecognizeOnce(std::vector<FaceHit>& hits, std::string* error) {{
        ++g_recog_count;
        g_events.push_back("recognize@" + std::to_string(g_now_us / 1'000'000));
        if (!g_current_step || !g_current_step->recog_ok) {{
            if (error) *error = "net err";
            return false;
        }}
        hits = g_current_step->hits;
        return true;
    }}

    void WatchLoop();
}};

{watch_loop_fn}

void reset_harness(int mode) {{
    g_now_us = 10'000'000;
    g_script.clear();
    g_script_idx = 0;
    g_current_step = nullptr;
    g_events.clear();
    g_wakes.clear();
    g_wake_times_s.clear();
    g_preconnect_count = 0;
    g_detect_count = 0;
    g_recog_count = 0;
    Application::GetInstance().state.store(kDeviceStateIdle);
}}

void run_watch(FaceService& svc) {{
    try {{
        svc.WatchLoop();
    }} catch (const StopLoop&) {{
    }}
}}

int main() {{
    // 1. Mode 0: never detects, never preconnects, never wakes.
    {{
        reset_harness(0);
        FaceService svc;
        svc.mode_ = 0;
        for (int i = 0; i < 6; ++i) {{
            g_script.push_back({{5'000'000, true, true, {{{{"alice", 95}}}}}});
        }}
        run_watch(svc);
        assert(g_detect_count == 0);
        assert(g_preconnect_count == 0);
        assert(g_recog_count == 0);
        assert(g_wakes.empty());
    }}

    // 2. Mode 1: human motion — preconnect once on arrival, confirm after duration_s=2,
    //    no preconnect during validating or cooldown, wake text is <f>有人</f>,
    //    single miss at t=32 + return at t=37 does NOT preconnect but still wakes at t=39;
    //    true departure (>=2 consecutive misses AND >=10s since last seen) DOES re-arm.
    {{
        reset_harness(1);
        FaceService svc;
        svc.mode_ = 1;
        svc.interval_s_ = 5;
        svc.duration_s_ = 2;
        svc.cooldown_s_ = 8;
        // t=15: face arrives -> preconnect #1, kIdle->kValidating (state_start=15)
        g_script.push_back({{5'000'000, true, true, {{}}}});
        // t=16: validating -> no preconnect
        g_script.push_back({{1'000'000, true, true, {{}}}});
        // t=17: validating hits duration_s=2 -> wake #1, kValidating->kCooldown (state_start=17)
        g_script.push_back({{1'000'000, true, true, {{}}}});
        // t=22, 27: cooldown with face present -> no preconnect, stays in kCooldown
        g_script.push_back({{5'000'000, true, true, {{}}}});
        g_script.push_back({{5'000'000, true, true, {{}}}});
        // t=32: single miss and past cooldown (32-17=15>=8) -> kCooldown->kIdle, NOT re-armed
        g_script.push_back({{5'000'000, false, true, {{}}}});
        // t=37: face returns -> NO preconnect (only 1 miss), enters kValidating (state_start=37)
        g_script.push_back({{5'000'000, true, true, {{}}}});
        // t=38: validating -> no preconnect
        g_script.push_back({{1'000'000, true, true, {{}}}});
        // t=39: wake #2 (unchanged timing!), kValidating->kCooldown (state_start=39)
        g_script.push_back({{1'000'000, true, true, {{}}}});
        // t=44: true leave miss #1 (dt=5s < 10s, cooldown 44-39=5 < 8)
        g_script.push_back({{5'000'000, false, true, {{}}}});
        // t=49: true leave miss #2 (dt=10s >= 10s, cooldown 49-39=10 >= 8) -> RE-ARMED + kIdle
        g_script.push_back({{5'000'000, false, true, {{}}}});
        // t=54: face returns after true leave -> preconnect #2
        g_script.push_back({{5'000'000, true, true, {{}}}});
        // t=55: validating
        g_script.push_back({{1'000'000, true, true, {{}}}});
        // t=56: wake #3
        g_script.push_back({{1'000'000, true, true, {{}}}});

        run_watch(svc);
        assert(g_recog_count == 0);
        assert(g_preconnect_count == 2);
        assert(g_wakes.size() == 3);
        assert(g_wakes[0] == "<f>有人</f>");
        assert(g_wakes[1] == "<f>有人</f>");
        assert(g_wakes[2] == "<f>有人</f>");
        assert(g_wake_times_s[0] == 17);
        assert(g_wake_times_s[1] == 39);
        assert(g_wake_times_s[2] == 56);
        assert(g_events[0] == "detect@15");
        assert(g_events[1] == "preconnect@15");
        bool saw_preconnect_37 = false;
        bool saw_preconnect_54 = false;
        for (const auto& e : g_events) {{
            if (e == "preconnect@37") saw_preconnect_37 = true;
            if (e == "preconnect@54") saw_preconnect_54 = true;
        }}
        assert(!saw_preconnect_37);
        assert(saw_preconnect_54);
    }}

    // 3. Mode 2: smart greeting — preconnect MUST happen before RecognizeOnce,
    //    network failure leaves kIdle without re-triggering on same person,
    //    and known hit confirms & wakes with <f>alice</f>.
    {{
        reset_harness(2);
        FaceService svc;
        svc.mode_ = 2;
        svc.interval_s_ = 5;
        svc.duration_s_ = 2;
        svc.cooldown_s_ = 8;
        // t=15: face arrives, RecognizeOnce fails -> preconnect BEFORE recognize, stays kIdle
        g_script.push_back({{5'000'000, true, false, {{}}}});
        // t=20, 25, 30, 50: same person stays (even >30s past idle reclaim) -> NO repeat preconnect
        g_script.push_back({{5'000'000, true, true, {{{{"alice", 92}}}}}});
        g_script.push_back({{5'000'000, true, true, {{{{"alice", 92}}}}}});
        g_script.push_back({{5'000'000, true, true, {{{{"alice", 92}}}}}});
        g_script.push_back({{20'000'000, true, true, {{{{"alice", 92}}}}}});

        run_watch(svc);
        assert(g_preconnect_count == 1);
        assert(g_recog_count == 5);
        assert(g_events[0] == "detect@15");
        assert(g_events[1] == "preconnect@15");
        assert(g_events[2] == "recognize@15");
        // Confirm timing unchanged: t=20 enters kValidating, t=25 wakes (25-20=5>=2)
        // Wait: in kValidating gap_us is 1s, script advances 5s each step so wake fires at t=25.
        assert(g_wakes.size() == 1);
        assert(g_wakes[0] == "<f>alice</f>");
        assert(g_wake_times_s[0] == 25);
    }}

    // 4. Mode 3: sentry — familiar face stays >30s (DND, stays kIdle):
    //    preconnect fires ONCE on arrival, never re-triggers while same person stays,
    //    triggers again only after true departure (>=2 misses AND >=10s since last seen).
    {{
        reset_harness(3);
        FaceService svc;
        svc.mode_ = 3;
        svc.interval_s_ = 5;
        svc.duration_s_ = 2;
        svc.cooldown_s_ = 8;
        // t=15: familiar face arrives -> preconnect before recognize, DND (no wake)
        g_script.push_back({{5'000'000, true, true, {{{{"alice", 90}}}}}});
        // t=20..55: same familiar face stays 40s (past 30s channel reclaim) -> NO repeat preconnect
        for (int i = 0; i < 8; ++i) {{
            g_script.push_back({{5'000'000, true, true, {{{{"alice", 90}}}}}});
        }}
        // t=60: miss #1 (dt=5s < 10s)
        g_script.push_back({{5'000'000, false, true, {{}}}});
        // t=65: miss #2 (dt=10s >= 10s) -> RE-ARMED
        g_script.push_back({{5'000'000, false, true, {{}}}});
        // t=70: stranger arrives -> preconnect BEFORE recognize, enters kValidating
        g_script.push_back({{5'000'000, true, true, {{{{"unknown", 85}}}}}});
        // t=72: stranger persists 2s -> wake <f>陌生人</f>
        g_script.push_back({{2'000'000, true, true, {{{{"unknown", 85}}}}}});

        run_watch(svc);
        assert(g_preconnect_count == 2);
        assert(g_wakes.size() == 1);
        assert(g_wakes[0] == "<f>陌生人</f>");
        assert(g_wake_times_s[0] == 72);
        // First arrival ordering
        assert(g_events[0] == "detect@15");
        assert(g_events[1] == "preconnect@15");
        assert(g_events[2] == "recognize@15");
        // Second arrival ordering
        bool saw_order_70 = false;
        for (size_t i = 0; i + 2 < g_events.size(); ++i) {{
            if (g_events[i] == "detect@70" && g_events[i + 1] == "preconnect@70" &&
                g_events[i + 2] == "recognize@70") {{
                saw_order_70 = true;
            }}
        }}
        assert(saw_order_70);
    }}

    // 4b. Mode 3: familiar face alternating present/miss for >2 minutes -> only 1 preconnect.
    {{
        reset_harness(3);
        FaceService svc;
        svc.mode_ = 3;
        svc.interval_s_ = 5;
        // 28 ticks * 5s = 140s (>2 min), alternating true / false.
        for (int i = 0; i < 28; ++i) {{
            bool present = (i % 2 == 0);
            g_script.push_back({{5'000'000, present, true, {{{{"alice", 90}}}}}});
        }}
        run_watch(svc);
        assert(g_preconnect_count == 1);
        assert(g_wakes.empty());
        assert(g_events[0] == "detect@15");
        assert(g_events[1] == "preconnect@15");
        assert(g_events[2] == "recognize@15");
    }}

    // 4c. interval_s=1: 2 consecutive misses within <10s do NOT re-arm; true leave does.
    {{
        reset_harness(3);
        FaceService svc;
        svc.mode_ = 3;
        svc.interval_s_ = 1;
        // t=11: face arrives -> preconnect #1
        g_script.push_back({{1'000'000, true, true, {{{{"alice", 90}}}}}});
        // t=12, t=13: 2 consecutive misses, but dt=2s < 10s -> NOT re-armed
        g_script.push_back({{1'000'000, false, true, {{}}}});
        g_script.push_back({{1'000'000, false, true, {{}}}});
        // t=14: face returns -> NO preconnect
        g_script.push_back({{1'000'000, true, true, {{{{"alice", 90}}}}}});
        // t=15..24: 10 consecutive misses (last seen at t=14, reaches dt=10s at t=24) -> RE-ARMED
        for (int i = 0; i < 10; ++i) {{
            g_script.push_back({{1'000'000, false, true, {{}}}});
        }}
        // t=25: face returns -> preconnect #2
        g_script.push_back({{1'000'000, true, true, {{{{"alice", 90}}}}}});
        run_watch(svc);
        assert(g_preconnect_count == 2);
        bool saw_preconnect_11 = false;
        bool saw_preconnect_25 = false;
        for (const auto& e : g_events) {{
            if (e == "preconnect@11") saw_preconnect_11 = true;
            if (e == "preconnect@25") saw_preconnect_25 = true;
        }}
        assert(saw_preconnect_11);
        assert(saw_preconnect_25);
    }}

    // 4d. interval_s=60: single miss (>=10s) does NOT re-arm; 2nd miss re-arms.
    {{
        reset_harness(3);
        FaceService svc;
        svc.mode_ = 3;
        svc.interval_s_ = 60;
        // t=70: face arrives -> preconnect #1
        g_script.push_back({{60'000'000, true, true, {{{{"alice", 90}}}}}});
        // t=130: single miss (dt=60s >= 10s, but absent_count=1 < 2) -> NOT re-armed
        g_script.push_back({{60'000'000, false, true, {{}}}});
        // t=190: face still there -> NO preconnect
        g_script.push_back({{60'000'000, true, true, {{{{"alice", 90}}}}}});
        // t=250: miss #1
        g_script.push_back({{60'000'000, false, true, {{}}}});
        // t=310: miss #2 (dt=120s >= 10s, absent_count=2 >= 2) -> RE-ARMED
        g_script.push_back({{60'000'000, false, true, {{}}}});
        // t=370: face returns -> preconnect #2
        g_script.push_back({{60'000'000, true, true, {{{{"alice", 90}}}}}});
        run_watch(svc);
        assert(g_preconnect_count == 2);
        bool saw_preconnect_70 = false;
        bool saw_preconnect_370 = false;
        for (const auto& e : g_events) {{
            if (e == "preconnect@70") saw_preconnect_70 = true;
            if (e == "preconnect@370") saw_preconnect_370 = true;
        }}
        assert(saw_preconnect_70);
        assert(saw_preconnect_370);
    }}

    // 4e. Non-idle conversation lasting 60s: no detection runs, return to Idle with
    //     same person still present MUST NOT preconnect.
    {{
        reset_harness(3);
        FaceService svc;
        svc.mode_ = 3;
        svc.interval_s_ = 5;
        // t=15: face arrives -> preconnect #1
        g_script.push_back({{5'000'000, true, true, {{{{"alice", 90}}}}}});
        // t=20..75: device busy (Listening) for 60s -> WatchLoop skips DetectFaceLocal
        for (int i = 0; i < 12; ++i) {{
            g_script.push_back({{
                5'000'000,
                true,
                true,
                {{{{"alice", 90}}}},
                [&]() {{ Application::GetInstance().state.store(kDeviceStateListening); }},
                nullptr,
            }});
        }}
        // t=80: device back to Idle, same person still there -> NO preconnect
        g_script.push_back({{
            5'000'000,
            true,
            true,
            {{{{"alice", 90}}}},
            [&]() {{ Application::GetInstance().state.store(kDeviceStateIdle); }},
            nullptr,
        }});
        run_watch(svc);
        assert(g_preconnect_count == 1);
        assert(g_detect_count == 2);
    }}

    // 5. Mode turned off during DetectFaceLocal(): MUST NOT preconnect, MUST reset edge state
    //    so re-enabling mode later triggers on a fresh arrival.
    {{
        reset_harness(2);
        FaceService svc;
        svc.mode_ = 2;
        svc.interval_s_ = 5;
        g_script.push_back({{
            5'000'000,
            true,
            true,
            {{{{"alice", 92}}}},
            nullptr,
            [&]() {{ svc.mode_.store(0); }},
        }});
        // Next tick sees mode=0 -> resets gate
        g_script.push_back({{5'000'000, true, true, {{{{"alice", 92}}}}}});
        // Re-enable mode=2 while face is present -> MUST preconnect!
        g_script.push_back({{
            5'000'000,
            true,
            true,
            {{{{"alice", 92}}}},
            [&]() {{ svc.mode_.store(2); }},
            nullptr,
        }});

        run_watch(svc);
        assert(g_preconnect_count == 1);
        assert(g_events[0] == "detect@15");
        // No preconnect@15!
        for (const auto& e : g_events) {{
            assert(e != "preconnect@15");
        }}
        bool saw_preconnect_25 = false;
        for (const auto& e : g_events) {{
            if (e == "preconnect@25") saw_preconnect_25 = true;
        }}
        assert(saw_preconnect_25);
    }}

    // 6. Device leaves Idle during DetectFaceLocal(): MUST NOT preconnect.
    {{
        reset_harness(2);
        FaceService svc;
        svc.mode_ = 2;
        svc.interval_s_ = 5;
        g_script.push_back({{
            5'000'000,
            true,
            true,
            {{{{"alice", 92}}}},
            nullptr,
            [&]() {{ Application::GetInstance().state.store(kDeviceStateListening); }},
        }});

        run_watch(svc);
        assert(g_preconnect_count == 0);
    }}

    return 0;
}}
"""
        compile_and_run(self, code, sanitizers=('address', 'undefined'))

    def test_verify_tool_registered_async_with_same_contract(self):
        face_cc = (D1001_DIR / 'face_service.cc').read_text(encoding='utf8')
        reg_fn = extract_block(face_cc, 'void FaceService::RegisterMcpTools()')

        code = f"""
#include <atomic>
#include <cassert>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <memory>
#include <string>
#include <variant>
#include <vector>

#define TAG "McpRegTest"
#define ESP_LOGW(...) ((void)0)

struct cJSON {{
    enum Kind {{ kObj, kArr, kStr, kNum }} kind = kObj;
    std::string str;
    double num = 0;
    std::vector<std::pair<std::string, cJSON*>> fields;
    std::vector<cJSON*> items;
}};
cJSON* cJSON_CreateObject() {{ return new cJSON{{cJSON::kObj}}; }}
cJSON* cJSON_AddArrayToObject(cJSON* o, const char* k) {{
    auto* a = new cJSON{{cJSON::kArr}};
    o->fields.push_back({{k, a}});
    return a;
}}
void cJSON_AddStringToObject(cJSON* o, const char* k, const char* v) {{
    auto* s = new cJSON{{cJSON::kStr, v}};
    o->fields.push_back({{k, s}});
}}
void cJSON_AddNumberToObject(cJSON* o, const char* k, double v) {{
    auto* n = new cJSON{{cJSON::kNum, "", v}};
    o->fields.push_back({{k, n}});
}}
void cJSON_AddItemToArray(cJSON* a, cJSON* item) {{ a->items.push_back(item); }}
void cJSON_Delete(cJSON* p) {{
    if (!p) return;
    for (auto& kv : p->fields) cJSON_Delete(kv.second);
    for (auto* it : p->items) cJSON_Delete(it);
    delete p;
}}
std::string json_str(const cJSON* p) {{
    if (p->kind == cJSON::kStr) return "\\"" + p->str + "\\"";
    if (p->kind == cJSON::kNum) return std::to_string(static_cast<int>(p->num));
    if (p->kind == cJSON::kArr) {{
        std::string s = "[";
        for (size_t i = 0; i < p->items.size(); ++i) {{
            if (i) s += ",";
            s += json_str(p->items[i]);
        }}
        return s + "]";
    }}
    std::string s = "{{";
    for (size_t i = 0; i < p->fields.size(); ++i) {{
        if (i) s += ",";
        s += "\\"" + p->fields[i].first + "\\":" + json_str(p->fields[i].second);
    }}
    return s + "}}";
}}
char* cJSON_PrintUnformatted(const cJSON* p) {{
    std::string s = json_str(p);
    char* out = static_cast<char*>(std::malloc(s.size() + 1));
    std::memcpy(out, s.c_str(), s.size() + 1);
    return out;
}}
void cJSON_free(void* p) {{ std::free(p); }}

enum PropertyType {{ kPropertyTypeInteger }};
struct Property {{
    std::string name;
    Property(const std::string& n, PropertyType, int, int, int) : name(n) {{}}
    template <typename T> T value() const {{ return -1; }}
}};
struct PropertyList {{
    std::vector<Property> props;
    PropertyList() = default;
    PropertyList(std::initializer_list<Property> l) : props(l) {{}}
    Property operator[](const char*) const {{ return Property("", kPropertyTypeInteger, -1, -1, 1); }}
}};
using ReturnValue = std::variant<bool, int, std::string>;
using ToolCallback = std::function<ReturnValue(const PropertyList&)>;

struct McpTool {{
    std::string name;
    std::string description;
    PropertyList properties;
    ToolCallback callback;
    bool async = false;
    bool async_set_before_add = false;
    McpTool(std::string n, std::string d, PropertyList p, ToolCallback cb)
        : name(std::move(n)), description(std::move(d)), properties(std::move(p)), callback(std::move(cb)) {{}}
    void set_async(bool v) {{ async = v; }}
}};

struct McpServer {{
    std::vector<std::unique_ptr<McpTool>> tools;
    static McpServer& GetInstance() {{
        static McpServer s;
        return s;
    }}
    void AddTool(std::unique_ptr<McpTool> t) {{
        t->async_set_before_add = t->async;
        tools.push_back(std::move(t));
    }}
    void AddTool(const std::string& n, const std::string& d, const PropertyList& p, ToolCallback cb) {{
        AddTool(std::make_unique<McpTool>(n, d, p, std::move(cb)));
    }}
}};

struct Settings {{
    Settings(const char*, bool) {{}}
    void SetInt(const char*, int) {{}}
}};

struct FaceHit {{ std::string name; int score = 0; }};

class FaceService {{
public:
    static constexpr int kModeOff = 0;
    std::atomic<bool> model_available_{{true}};
    std::atomic<int> mode_{{0}}, interval_s_{{5}}, threshold_{{60}}, duration_s_{{2}}, cooldown_s_{{8}}, known_only_{{1}};
    bool next_ok = true;
    std::vector<FaceHit> next_hits = {{{{"harvest", 92}}}};
    std::string next_err = "boom";

    bool RecognizeOnce(std::vector<FaceHit>& hits, std::string* error) {{
        if (!next_ok) {{
            if (error) *error = next_err;
            return false;
        }}
        hits = next_hits;
        return true;
    }}
    std::string StatusJson() {{ return "{{}}"; }}
    void RegisterMcpTools();
}};

{reg_fn}

int main() {{
    FaceService svc;
    svc.RegisterMcpTools();
    auto& tools = McpServer::GetInstance().tools;
    assert(tools.size() == 3);

    McpTool* verify = nullptr;
    for (auto& t : tools) {{
        if (t->name == "self.face.verify") verify = t.get();
        else assert(!t->async);
    }}
    assert(verify != nullptr);
    assert(verify->async);
    assert(verify->async_set_before_add);
    assert(verify->properties.props.empty());
    assert(verify->description.find("self.face.verify") == std::string::npos);
    assert(verify->description.find("{{\\"faces\\":[{{\\"name\\":\\"harvest\\",\\"score\\":92}}]}}") != std::string::npos);

    auto ok_res = verify->callback(PropertyList());
    assert(std::get<std::string>(ok_res) == "{{\\"faces\\":[{{\\"name\\":\\"harvest\\",\\"score\\":92}}]}}");

    svc.next_ok = false;
    auto err_res = verify->callback(PropertyList());
    assert(std::get<std::string>(err_res) == "{{\\"error\\":\\"boom\\"}}");
    return 0;
}}
"""
        compile_and_run(self, code, sanitizers=('address', 'undefined'))

    def test_camera_explain_url_concurrency_tsan_and_background_cap(self):
        cam_h = (D1001_DIR / 'd1001_camera.h').read_text(encoding='utf8')
        cam_cc = (D1001_DIR / 'd1001_camera.cc').read_text(encoding='utf8')
        set_url_fn = extract_block(cam_cc, 'void D1001Camera::SetExplainUrl(')
        explain_wrapper = extract_block(
            cam_cc,
            'std::expected<std::string, std::string> D1001Camera::Explain(const std::string& question)',
        )
        capture_raw_fn = extract_block(cam_cc, 'bool D1001Camera::CaptureRaw(RawFrame& out)')
        supports_bg = extract_statement(cam_h, 'bool SupportsBackgroundCapture() const override', '}')
        set_preview = extract_statement(cam_h, 'void SetPreviewEnabled(bool enabled)', '}')

        code = f"""
#include <atomic>
#include <cassert>
#include <chrono>
#include <cstdint>
#include <expected>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

struct Camera {{
    virtual ~Camera() = default;
    virtual bool SupportsBackgroundCapture() const {{ return false; }}
    virtual void SetExplainUrl(const std::string&, const std::string&) = 0;
    virtual std::expected<std::string, std::string> Explain(const std::string&) = 0;
    virtual std::expected<std::string, std::string> Explain(const std::string&,
                                                            const std::string&,
                                                            const std::string&) = 0;
}};

class D1001Camera : public Camera {{
public:
    struct RawFrame {{
        const uint8_t* data;
        uint16_t width;
        uint16_t height;
        uint32_t v4l2_format;
    }};
    struct {{
        uint8_t* data = nullptr;
        size_t len = 0;
        uint16_t width = 640;
        uint16_t height = 480;
        uint32_t format = 1;
    }} frame_;
    uint8_t dummy_pixel = 0;
    std::shared_ptr<std::atomic<bool>> preview_enabled_ =
        std::make_shared<std::atomic<bool>>(true);
    std::recursive_mutex capture_mutex_;
    std::mutex explain_url_mutex_;
    std::string explain_url_;
    std::string explain_token_;

    std::atomic<bool> in_explain{{false}};
    std::atomic<bool> release_explain{{false}};
    std::atomic<int> seen_preview_in_capture{{0}};
    bool last_preview_seen = true;

    bool Capture() {{
        std::lock_guard<std::recursive_mutex> lock(capture_mutex_);
        last_preview_seen = preview_enabled_->load(std::memory_order_acquire);
        ++seen_preview_in_capture;
        frame_.data = &dummy_pixel;
        frame_.len = 1;
        return true;
    }}

    {supports_bg}
    {set_preview}

    void SetExplainUrl(const std::string& url, const std::string& token) override;
    std::expected<std::string, std::string> Explain(const std::string& question) override;
    std::expected<std::string, std::string> Explain(const std::string& question,
                                                    const std::string& url,
                                                    const std::string& token) override {{
        std::lock_guard<std::recursive_mutex> lock(capture_mutex_);
        in_explain.store(true, std::memory_order_release);
        // Verify url/token match a single consistent pair written by SetExplainUrl.
        auto suffix = url.substr(url.rfind('/') + 1);
        assert("tok-" + suffix == token);
        while (!release_explain.load(std::memory_order_acquire)) {{
            std::this_thread::yield();
        }}
        in_explain.store(false, std::memory_order_release);
        return url + "|" + token;
    }}
    bool CaptureRaw(RawFrame& out);
}};

{set_url_fn}
{explain_wrapper}
{capture_raw_fn}

int main() {{
    D1001Camera cam;
    Camera& base = cam;
    assert(base.SupportsBackgroundCapture());

    // 1. CaptureRaw restores previous preview_enabled_ state (both true and false).
    D1001Camera::RawFrame rf{{}};
    cam.SetPreviewEnabled(true);
    assert(cam.CaptureRaw(rf));
    assert(!cam.last_preview_seen);
    assert(cam.preview_enabled_->load());

    cam.SetPreviewEnabled(false);
    assert(cam.CaptureRaw(rf));
    assert(!cam.last_preview_seen);
    assert(!cam.preview_enabled_->load());
    cam.SetPreviewEnabled(true);

    // 2. SetExplainUrl MUST NOT block while Explain holds capture_mutex_.
    cam.SetExplainUrl("https://host/0", "tok-0");
    std::thread blocked_explain([&]() {{
        auto res = cam.Explain("what?");
        assert(res.has_value());
        assert(*res == "https://host/0|tok-0");
    }});
    while (!cam.in_explain.load(std::memory_order_acquire)) {{
        std::this_thread::yield();
    }}
    // Update URL while capture_mutex_ is held by Explain().
    cam.SetExplainUrl("https://host/999", "tok-999");
    cam.release_explain.store(true, std::memory_order_release);
    blocked_explain.join();

    // 3. Heavy concurrent SetExplainUrl + Explain stress under TSan.
    std::atomic<bool> stop{{false}};
    std::thread writer([&]() {{
        for (int i = 1; i <= 2000; ++i) {{
            std::string s = std::to_string(i);
            cam.SetExplainUrl("https://host/" + s, "tok-" + s);
        }}
        stop.store(true, std::memory_order_release);
    }});
    std::thread reader([&]() {{
        int calls = 0;
        while (!stop.load(std::memory_order_acquire) || calls < 200) {{
            auto res = cam.Explain("q");
            assert(res.has_value());
            ++calls;
        }}
    }});
    writer.join();
    reader.join();
    return 0;
}}
"""
        compile_and_run(self, code, sanitizers=('thread',))

    def test_recognize_once_and_status_json_pair_consistency_tsan(self):
        face_cc = (D1001_DIR / 'face_service.cc').read_text(encoding='utf8')
        recog_fn = extract_block(face_cc, 'bool FaceService::RecognizeOnce(')
        status_fn = extract_block(face_cc, 'std::string FaceService::StatusJson()')

        code = f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <vector>

std::atomic<int64_t> g_seq{{0}};
int64_t esp_timer_get_time() {{ return g_seq.fetch_add(1000); }}
int mbedtls_base64_encode(unsigned char*, size_t, size_t*, const unsigned char*, size_t) {{ return -1; }}

struct cJSON {{
    enum Kind {{ kObj, kArr, kStr, kNum, kBool, kRaw }} kind = kObj;
    char* valuestring = nullptr;
    double valuedouble = 0;
    bool b = false;
    cJSON* child = nullptr;
    cJSON* next = nullptr;
    std::string key;
}};
static char* dup_str(const char* s) {{
    size_t n = std::strlen(s) + 1;
    char* p = static_cast<char*>(std::malloc(n));
    std::memcpy(p, s, n);
    return p;
}}
cJSON* cJSON_CreateObject() {{ return new cJSON{{cJSON::kObj}}; }}
cJSON* cJSON_CreateArray() {{ return new cJSON{{cJSON::kArr}}; }}
static void append_child(cJSON* parent, cJSON* child) {{
    if (!parent->child) {{ parent->child = child; return; }}
    cJSON* cur = parent->child;
    while (cur->next) cur = cur->next;
    cur->next = child;
}}
void cJSON_AddStringToObject(cJSON* o, const char* k, const char* v) {{
    auto* c = new cJSON{{cJSON::kStr, dup_str(v)}};
    c->key = k;
    append_child(o, c);
}}
void cJSON_AddNumberToObject(cJSON* o, const char* k, double v) {{
    auto* c = new cJSON{{cJSON::kNum, nullptr, v}};
    c->key = k;
    append_child(o, c);
}}
void cJSON_AddBoolToObject(cJSON* o, const char* k, bool v) {{
    auto* c = new cJSON{{cJSON::kBool, nullptr, 0, v}};
    c->key = k;
    append_child(o, c);
}}
void cJSON_AddRawToObject(cJSON* o, const char* k, const char* v) {{
    auto* c = new cJSON{{cJSON::kRaw, dup_str(v)}};
    c->key = k;
    append_child(o, c);
}}
void cJSON_AddItemToArray(cJSON* a, cJSON* item) {{ append_child(a, item); }}
cJSON* cJSON_GetObjectItem(cJSON* o, const char* k) {{
    for (cJSON* c = o ? o->child : nullptr; c; c = c->next) {{
        if (c->key == k) return c;
    }}
    return nullptr;
}}
#define cJSON_ArrayForEach(element, array) \\
    for (element = (array != nullptr) ? (array)->child : nullptr; element != nullptr; element = element->next)
bool cJSON_IsString(const cJSON* p) {{ return p && p->kind == cJSON::kStr; }}
bool cJSON_IsNumber(const cJSON* p) {{ return p && p->kind == cJSON::kNum; }}
bool cJSON_IsTrue(const cJSON* p) {{ return p && p->kind == cJSON::kBool && p->b; }}
cJSON* cJSON_Parse(const char* s) {{
    auto* root = cJSON_CreateObject();
    auto* arr = cJSON_CreateArray();
    arr->key = "faces";
    append_child(root, arr);
    std::string str(s);
    auto npos = str.find("\\"name\\":\\"");
    if (npos != std::string::npos) {{
        auto nstart = npos + 8;
        auto nend = str.find('"', nstart);
        auto spos = str.find("\\"score\\":", nend);
        int score = std::atoi(str.c_str() + spos + 8);
        auto* item = cJSON_CreateObject();
        cJSON_AddStringToObject(item, "name", str.substr(nstart, nend - nstart).c_str());
        cJSON_AddNumberToObject(item, "score", score);
        cJSON_AddItemToArray(arr, item);
    }}
    return root;
}}
static std::string to_json(const cJSON* p) {{
    if (p->kind == cJSON::kStr) return std::string("\\"") + p->valuestring + "\\"";
    if (p->kind == cJSON::kRaw) return p->valuestring;
    if (p->kind == cJSON::kBool) return p->b ? "true" : "false";
    if (p->kind == cJSON::kNum) return std::to_string(static_cast<long long>(p->valuedouble));
    if (p->kind == cJSON::kArr) {{
        std::string s = "[";
        for (cJSON* c = p->child; c; c = c->next) {{
            if (c != p->child) s += ",";
            s += to_json(c);
        }}
        return s + "]";
    }}
    std::string s = "{{";
    for (cJSON* c = p->child; c; c = c->next) {{
        if (c != p->child) s += ",";
        s += "\\"" + c->key + "\\":" + to_json(c);
    }}
    return s + "}}";
}}
char* cJSON_PrintUnformatted(const cJSON* p) {{ return dup_str(to_json(p).c_str()); }}
void cJSON_free(void* p) {{ std::free(p); }}
void cJSON_Delete(cJSON* p) {{
    while (p) {{
        cJSON* next = p->next;
        if (p->child) cJSON_Delete(p->child);
        if (p->valuestring) std::free(p->valuestring);
        delete p;
        p = next;
    }}
}}

struct Http {{
    void SetTimeout(int) {{}}
    void SetHeader(const std::string&, const std::string&) {{}}
    bool Open(const std::string&, const std::string&) {{ return true; }}
    bool Write(const char*, size_t) {{ return true; }}
    std::optional<int> GetStatusCode() {{ return 200; }}
    std::string ReadAll() {{
        return "{{\\"faces\\":[{{\\"name\\":\\"u\\",\\"score\\":80}}]}}";
    }}
    void Close() {{}}
}};
struct Network {{
    std::unique_ptr<Http> CreateHttp(int) {{ return std::make_unique<Http>(); }}
}};
struct Board {{
    Network net;
    static Board& GetInstance() {{
        static Board b;
        return b;
    }}
    Network* GetNetwork() {{ return &net; }}
}};
struct D1001Camera {{
    std::recursive_mutex mu;
    bool preview = true;
    std::recursive_mutex& capture_mutex() {{ return mu; }}
    void SetPreviewEnabled(bool e) {{
        std::lock_guard<std::recursive_mutex> lock(mu);
        preview = e;
    }}
    bool CaptureToJpeg(std::vector<uint8_t>& out) {{
        std::lock_guard<std::recursive_mutex> lock(mu);
        assert(!preview);
        out = {{0xFF, 0xD8, 0xFF, 0xD9}};
        return true;
    }}
}};
struct FaceHit {{ std::string name; int score = 0; }};

class FaceService {{
public:
    D1001Camera* camera_;
    std::mutex mutex_;
    std::atomic<bool> model_available_{{true}};
    std::atomic<int> mode_{{2}}, interval_s_{{5}}, threshold_{{60}}, duration_s_{{2}}, cooldown_s_{{8}}, known_only_{{1}}, api_{{0}}, det_thr0_{{5}}, det_thr1_{{50}};
    std::string endpoint_ = "http://recognizer.local/verify";
    std::string last_result_ = "[]";
    std::atomic<int64_t> last_ts_ms_{{0}};

    explicit FaceService(D1001Camera* cam) : camera_(cam) {{}}
    bool RecognizeOnce(std::vector<FaceHit>& hits, std::string* error = nullptr);
    std::string StatusJson();
}};

{recog_fn}
{status_fn}

int main() {{
    D1001Camera cam;
    FaceService svc(&cam);
    std::atomic<bool> stop{{false}};
    auto worker = [&]() {{
        for (int i = 0; i < 150; ++i) {{
            std::vector<FaceHit> hits;
            std::string err;
            assert(svc.RecognizeOnce(hits, &err));
            assert(hits.size() == 1 && hits[0].name == "u" && hits[0].score == 80);
        }}
    }};
    std::thread t1(worker);
    std::thread t2(worker);
    std::thread reader([&]() {{
        while (!stop.load(std::memory_order_acquire)) {{
            std::string s = svc.StatusJson();
            assert(s.find("\\"last\\":") != std::string::npos);
            assert(s.find("\\"last_ts_ms\\":") != std::string::npos);
            if (s.find("\\"last\\":[{{\\"name\\"") != std::string::npos) {{
                assert(s.find("\\"last_ts_ms\\":0,") == std::string::npos);
                assert(s.find("\\"last_ts_ms\\":0}}") == std::string::npos);
            }}
        }}
    }});
    t1.join();
    t2.join();
    stop.store(true, std::memory_order_release);
    reader.join();
    assert(cam.preview);
    return 0;
}}
"""
        compile_and_run(self, code, sanitizers=('thread',))

    def test_camera_capture_preview_marshals_to_main_loop_and_frees_once(self):
        cam_h = (D1001_DIR / 'd1001_camera.h').read_text(encoding='utf8')
        cam_cc = (D1001_DIR / 'd1001_camera.cc').read_text(encoding='utf8')
        set_preview = extract_statement(cam_h, 'void SetPreviewEnabled(bool enabled)', '}')
        schedule_fn = (
            extract_block(cam_cc, 'static void SchedulePreviewImage(')
            if 'static void SchedulePreviewImage(' in cam_cc
            else ''
        )
        capture_fn = extract_block(cam_cc, 'bool D1001Camera::Capture()')
        dtor_fn = extract_block(cam_cc, 'D1001Camera::~D1001Camera()')
        dtor_preview_line = (
            'preview_enabled_->store(false, std::memory_order_release);'
            if 'preview_enabled_->store(false, std::memory_order_release);' in dtor_fn
            else ''
        )
        preview_tail_start = capture_fn.index('auto display = Board::GetInstance().GetDisplay();')
        preview_tail_body = capture_fn[preview_tail_start : capture_fn.rindex('}') + 1]

        code = f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <memory>
#include <mutex>
#include <thread>
#include <unordered_map>
#include <vector>

#define TAG "PreviewTest"
#define ESP_LOGE(...) ((void)0)
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2
#define V4L2_PIX_FMT_YUYV 1
#define V4L2_PIX_FMT_UYVY 2
#define V4L2_PIX_FMT_YUV420 3
#define V4L2_PIX_FMT_RGB24 4
#define V4L2_PIX_FMT_RGB565 5
using lv_color_format_t = int;
using v4l2_pix_fmt_t = uint32_t;
constexpr lv_color_format_t LV_COLOR_FORMAT_RGB565 = 1;

// Stubs for unused YUV conversion path in the extracted preview block.
struct esp_imgfx_color_convert_cfg_t {{
    struct {{ int16_t width; int16_t height; }} in_res;
    int in_pixel_fmt;
    int out_pixel_fmt;
    int color_space_std;
}};
using esp_imgfx_color_convert_handle_t = void*;
using esp_imgfx_err_t = int;
using esp_imgfx_pixel_fmt_t = int;
constexpr int ESP_IMGFX_PIXEL_FMT_RGB565_LE = 1;
constexpr int ESP_IMGFX_COLOR_SPACE_STD_BT601 = 1;
constexpr int ESP_IMGFX_ERR_OK = 0;
struct esp_imgfx_data_t {{ uint8_t* data; size_t data_len; }};
int esp_imgfx_color_convert_open(esp_imgfx_color_convert_cfg_t*, esp_imgfx_color_convert_handle_t*) {{ return -1; }}
int esp_imgfx_color_convert_process(esp_imgfx_color_convert_handle_t, esp_imgfx_data_t*, esp_imgfx_data_t*) {{ return -1; }}
void esp_imgfx_color_convert_close(esp_imgfx_color_convert_handle_t) {{}}

// Track every allocation and free to prove exact single-free on every path.
std::mutex g_alloc_mu;
std::unordered_map<void*, int> g_live_allocs;
int g_total_allocs = 0;
int g_total_frees = 0;

void* heap_caps_malloc(size_t n, int) {{
    void* p = std::malloc(n);
    assert(p != nullptr);
    std::lock_guard<std::mutex> lock(g_alloc_mu);
    ++g_total_allocs;
    g_live_allocs[p] = 1;
    return p;
}}
void heap_caps_free(void* p) {{
    assert(p != nullptr);
    std::lock_guard<std::mutex> lock(g_alloc_mu);
    auto it = g_live_allocs.find(p);
    assert(it != g_live_allocs.end() && it->second == 1);
    g_live_allocs.erase(it);
    ++g_total_frees;
    std::free(p);
}}

struct LvglImage {{
    virtual ~LvglImage() = default;
}};
struct LvglAllocatedImage : public LvglImage {{
    uint8_t* data = nullptr;
    size_t size = 0;
    int width = 0;
    int height = 0;
    int stride = 0;
    int cf = 0;
    LvglAllocatedImage(void* d, size_t s, int w, int h, int st, int c)
        : data(static_cast<uint8_t*>(d)), size(s), width(w), height(h), stride(st), cf(c) {{}}
    ~LvglAllocatedImage() override {{
        if (data) {{
            heap_caps_free(data);
            data = nullptr;
        }}
    }}
}};

std::thread::id g_main_thread_id;
std::atomic<bool> g_mutex_held_by_capture{{false}};

struct Display {{
    std::atomic<int> preview_calls{{0}};
    std::thread::id last_call_thread;
    bool mutex_held_on_call = false;
    void SetPreviewImage(std::unique_ptr<LvglImage> image) {{
        assert(image != nullptr);
        last_call_thread = std::this_thread::get_id();
        mutex_held_on_call = g_mutex_held_by_capture.load(std::memory_order_acquire);
        preview_calls.fetch_add(1, std::memory_order_acq_rel);
        // Check that SetPreviewImage ONLY runs on the main-loop thread.
        assert(last_call_thread == g_main_thread_id);
        assert(!mutex_held_on_call);
        // image destructor frees buffer here (exact single-free).
    }}
}};

struct Board {{
    std::atomic<Display*> display{{nullptr}};
    static Board& GetInstance() {{
        static Board b;
        return b;
    }}
    Display* GetDisplay() {{ return display.load(std::memory_order_acquire); }}
}};

struct Application {{
    std::mutex mu;
    std::vector<std::function<void()>> queue;
    int schedule_calls = 0;
    bool mutex_held_on_schedule = false;
    static Application& GetInstance() {{
        static Application a;
        return a;
    }}
    void Schedule(std::function<void()>&& cb) {{
        // Copyable check for std::function<void()>
        std::function<void()> copy = cb;
        (void)copy;
        std::lock_guard<std::mutex> lock(mu);
        ++schedule_calls;
        queue.push_back(std::move(cb));
    }}
    void DrainOnMainThread() {{
        assert(std::this_thread::get_id() == g_main_thread_id);
        std::vector<std::function<void()>> batch;
        {{
            std::lock_guard<std::mutex> lock(mu);
            batch.swap(queue);
        }}
        for (auto& fn : batch) {{
            fn();
        }}
    }}
    void DropAll() {{
        std::lock_guard<std::mutex> lock(mu);
        queue.clear();
    }}
}};

{schedule_fn}

class D1001Camera {{
public:
    struct {{
        uint8_t* data = nullptr;
        size_t len = 0;
        uint16_t width = 4;
        uint16_t height = 4;
        v4l2_pix_fmt_t format = V4L2_PIX_FMT_RGB565;
    }} frame_;
    std::shared_ptr<std::atomic<bool>> preview_enabled_ =
        std::make_shared<std::atomic<bool>>(true);
    std::recursive_mutex capture_mutex_;

    ~D1001Camera() {{
        {dtor_preview_line}
    }}

    {set_preview}

    bool RunPreviewTail() {{
        std::lock_guard<std::recursive_mutex> lock(capture_mutex_);
        g_mutex_held_by_capture.store(true, std::memory_order_release);
        struct Guard {{
            ~Guard() {{ g_mutex_held_by_capture.store(false, std::memory_order_release); }}
        }} g;
        {preview_tail_body}
}};

static void check_no_leaks(int expected_total) {{
    std::lock_guard<std::mutex> lock(g_alloc_mu);
    assert(g_live_allocs.empty());
    assert(g_total_allocs == expected_total);
    assert(g_total_frees == expected_total);
}}

int main() {{
    g_main_thread_id = std::this_thread::get_id();
    std::vector<uint8_t> pixels(4 * 4 * 2, 0xAB);
    Display disp;
    Board::GetInstance().display.store(&disp, std::memory_order_release);

    // 1. Worker thread Capture() -> preview executes ONLY on main-loop thread,
    //    without capture_mutex_ held; freed exactly once.
    {{
        D1001Camera cam;
        cam.frame_.data = pixels.data();
        cam.frame_.len = pixels.size();
        std::thread worker([&]() {{ assert(cam.RunPreviewTail()); }});
        worker.join();
        assert(disp.preview_calls.load() == 0);
        assert(Application::GetInstance().schedule_calls == 1);
        Application::GetInstance().DrainOnMainThread();
        assert(disp.preview_calls.load() == 1);
        check_no_leaks(1);
    }}

    // 2. Queued closure dropped/destroyed without running -> freed exactly once.
    {{
        D1001Camera cam;
        cam.frame_.data = pixels.data();
        cam.frame_.len = pixels.size();
        std::thread worker([&]() {{ assert(cam.RunPreviewTail()); }});
        worker.join();
        Application::GetInstance().DropAll();
        assert(disp.preview_calls.load() == 1);
        check_no_leaks(2);
    }}

    // 3. Preview disabled before Capture() -> not scheduled, not displayed, freed once.
    {{
        D1001Camera cam;
        cam.frame_.data = pixels.data();
        cam.frame_.len = pixels.size();
        cam.SetPreviewEnabled(false);
        std::thread worker([&]() {{ assert(cam.RunPreviewTail()); }});
        worker.join();
        assert(Application::GetInstance().schedule_calls == 2);
        Application::GetInstance().DrainOnMainThread();
        assert(disp.preview_calls.load() == 1);
        check_no_leaks(3);
    }}

    // 4. Preview disabled AFTER Capture() but BEFORE main loop executes closure ->
    //    not displayed, freed once.
    {{
        D1001Camera cam;
        cam.frame_.data = pixels.data();
        cam.frame_.len = pixels.size();
        std::thread worker([&]() {{ assert(cam.RunPreviewTail()); }});
        worker.join();
        cam.SetPreviewEnabled(false);
        Application::GetInstance().DrainOnMainThread();
        assert(disp.preview_calls.load() == 1);
        check_no_leaks(4);
    }}

    // 5. Display becomes nullptr before main loop executes closure ->
    //    not displayed, freed once.
    {{
        D1001Camera cam;
        cam.frame_.data = pixels.data();
        cam.frame_.len = pixels.size();
        std::thread worker([&]() {{ assert(cam.RunPreviewTail()); }});
        worker.join();
        Board::GetInstance().display.store(nullptr, std::memory_order_release);
        Application::GetInstance().DrainOnMainThread();
        assert(disp.preview_calls.load() == 1);
        Board::GetInstance().display.store(&disp, std::memory_order_release);
        check_no_leaks(5);
    }}

    // 6. Camera destroyed before main loop executes closure -> no dangling `this`,
    //    preview dropped cleanly, freed once.
    {{
        auto cam = std::make_unique<D1001Camera>();
        cam->frame_.data = pixels.data();
        cam->frame_.len = pixels.size();
        std::thread worker([&]() {{ assert(cam->RunPreviewTail()); }});
        worker.join();
        cam.reset();
        Application::GetInstance().DrainOnMainThread();
        assert(disp.preview_calls.load() == 1);
        check_no_leaks(6);
    }}

    // 7. Synchronous fallback on main loop thread -> runs on main loop, freed once.
    {{
        D1001Camera cam;
        cam.frame_.data = pixels.data();
        cam.frame_.len = pixels.size();
        const int before = disp.preview_calls.load();
        assert(cam.RunPreviewTail());
        Application::GetInstance().DrainOnMainThread();
        assert(disp.preview_calls.load() == before + 1);
        check_no_leaks(7);
    }}
    return 0;
}}
"""
        compile_and_run(self, code, sanitizers=('address', 'undefined'))


if __name__ == '__main__':
    unittest.main()
