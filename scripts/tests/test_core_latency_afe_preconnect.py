"""Host-side C++23 unit tests exercising real production code for:
1. 5-stage turn latency tracking + playback underrun/drop accounting
2. Multichannel audio-testing channel-0 extraction (1/2/3ch MMR/4ch)
3. AFE Kconfig defaults (NS=n, AGC=n, VAD_MODE=0) and enabled config mapping
4. PreconnectAudioChannel() state gating, cooldown debounce, and idle/disconnect cleanup
"""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def block(text, marker):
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


def compile_and_run(test_case, code, extra_flags=()):
    compiler = shlex.split(os.environ.get('CXX', 'g++'))
    if not compiler or shutil.which(compiler[0]) is None:
        compiler = ['c++']
    if shutil.which(compiler[0]) is None:
        test_case.skipTest('requires a host C++23 compiler (g++ or c++)')
    with tempfile.TemporaryDirectory() as directory:
        src = Path(directory) / 'test.cc'
        exe = Path(directory) / 'test_bin'
        src.write_text(code, encoding='utf8')
        compiled = subprocess.run(
            [
                *compiler,
                '-std=c++23',
                '-fsanitize=undefined',
                '-fno-sanitize-recover=undefined',
                '-pthread',
                *extra_flags,
                str(src),
                '-o',
                str(exe),
            ],
            capture_output=True,
            text=True,
        )
        test_case.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
        result = subprocess.run([str(exe)], capture_output=True, text=True)
        test_case.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class CoreLatencyAfePreconnectTests(unittest.TestCase):
    def test_kconfig_afe_options_and_defaults(self):
        kconfig = (ROOT / 'main/Kconfig.projbuild').read_text(encoding='utf8')
        self.assertRegex(
            kconfig,
            r'config AUDIO_AFE_NS_ENABLE\s+bool[^\n]*\n\s+default n\b',
        )
        self.assertRegex(
            kconfig,
            r'config AUDIO_AFE_AGC_ENABLE\s+bool[^\n]*\n\s+default n\b',
        )
        self.assertRegex(
            kconfig,
            r'config AUDIO_AFE_VAD_MODE\s+int[^\n]*\n\s+range 0 4\n\s+default 0\b',
        )

    def test_afe_kconfig_defaults_and_enabled_mapping(self):
        afe_cc = (ROOT / 'main/audio/engines/afe_audio_engine.cc').read_text(encoding='utf8')
        config_start = afe_cc.index('#if CONFIG_USE_AUDIO_PROCESSOR')
        config_end = afe_cc.index('AfeAudioEngine::AfeAudioEngine()')
        afe_config_prelude = afe_cc[config_start:config_end]
        init_method = block(afe_cc, 'bool AfeAudioEngine::Initialize(')

        driver = f"""
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <functional>
#include <memory>
#include <string>
#include <string_view>
#include <vector>

#define TAG "AfeTest"
std::vector<std::string> info_logs;
#define ESP_LOGI(tag, fmt, ...) do {{ \\
    char buf[512]; \\
    std::snprintf(buf, sizeof(buf), fmt, ##__VA_ARGS__); \\
    info_logs.emplace_back(buf); \\
}} while (0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)

#define ESP_WN_PREFIX "wn"
#define ESP_MN_PREFIX "mn"
#define ESP_VADN_PREFIX "vadn"
#define MALLOC_CAP_INTERNAL 0
#define MALLOC_CAP_SPIRAM 1

enum vad_mode_t {{ VAD_MODE_0 = 0, VAD_MODE_1 = 1, VAD_MODE_2 = 2, VAD_MODE_3 = 3, VAD_MODE_4 = 4 }};
enum afe_type_t {{ AFE_TYPE_FD = 1 }};
enum afe_mode_t {{ AFE_MODE_LOW_COST = 0 }};
enum aec_mode_t {{ AEC_MODE_FD_LOW_COST = 0 }};
enum aec_nlp_level_t {{ AEC_NLP_LEVEL_VERYAGGR = 3 }};
enum afe_memory_alloc_mode_t {{ AFE_MEMORY_ALLOC_MORE_PSRAM = 2 }};

struct srmodel_list_t {{
    int num = 0;
    char** model_name = nullptr;
}};
srmodel_list_t* esp_srmodel_init(const char*) {{ return nullptr; }}
char* esp_srmodel_filter(srmodel_list_t*, const char*, const char*) {{ return nullptr; }}
const char* esp_srmodel_get_wake_words(srmodel_list_t*, const char*) {{ return nullptr; }}

struct afe_config_t {{
    std::string input_format;
    bool aec_init = false;
    aec_mode_t aec_mode = AEC_MODE_FD_LOW_COST;
    aec_nlp_level_t aec_nlp_level = AEC_NLP_LEVEL_VERYAGGR;
    bool ns_init = true;
    bool vad_init = false;
    vad_mode_t vad_mode = VAD_MODE_4;
    int vad_min_noise_ms = 0;
    char* vad_model_name = nullptr;
    bool wakenet_init = false;
    char* wakenet_model_name = nullptr;
    char* wakenet_model_name_2 = nullptr;
    bool agc_init = true;
    afe_memory_alloc_mode_t memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
}};

afe_config_t g_captured_cfg;
afe_config_t* afe_config_init(const char* input_format, srmodel_list_t*, afe_type_t, afe_mode_t) {{
    auto* cfg = new afe_config_t();
    cfg->input_format = input_format;
    return cfg;
}}
void afe_config_free(afe_config_t* cfg) {{ delete cfg; }}

struct esp_afe_sr_data_t {{ int dummy = 1; }};
struct esp_afe_sr_iface_t {{
    esp_afe_sr_data_t* (*create_from_config)(afe_config_t*);
    void (*destroy)(esp_afe_sr_data_t*);
    void (*disable_wakenet)(esp_afe_sr_data_t*);
    void (*disable_aec)(esp_afe_sr_data_t*);
    void (*print_pipeline)(esp_afe_sr_data_t*);
    int (*get_feed_chunksize)(esp_afe_sr_data_t*);
    int (*get_fetch_chunksize)(esp_afe_sr_data_t*);
}};

esp_afe_sr_data_t g_afe_data;
esp_afe_sr_iface_t g_afe_iface = {{
    .create_from_config = [](afe_config_t* cfg) -> esp_afe_sr_data_t* {{
        g_captured_cfg = *cfg;
        return &g_afe_data;
    }},
    .destroy = [](esp_afe_sr_data_t*) {{}},
    .disable_wakenet = [](esp_afe_sr_data_t*) {{}},
    .disable_aec = [](esp_afe_sr_data_t*) {{}},
    .print_pipeline = [](esp_afe_sr_data_t*) {{}},
    .get_feed_chunksize = [](esp_afe_sr_data_t*) {{ return 512; }},
    .get_fetch_chunksize = [](esp_afe_sr_data_t*) {{ return 512; }},
}};
const esp_afe_sr_iface_t* esp_afe_handle_from_config(afe_config_t*) {{ return &g_afe_iface; }}

unsigned heap_caps_get_free_size(int) {{ return 100000; }}
unsigned heap_caps_get_minimum_free_size(int) {{ return 90000; }}
unsigned heap_caps_get_largest_free_block(int) {{ return 80000; }}
void* heap_caps_malloc(size_t n, int) {{ return std::malloc(n); }}

using StackType_t = uint8_t;
struct StaticTask_t {{ int dummy; }};
using TaskHandle_t = void*;
using EventGroupHandle_t = void*;
void xEventGroupClearBits(EventGroupHandle_t, unsigned) {{}}
void vTaskDelete(void*) {{}}
TaskHandle_t xTaskCreateStatic(void (*)(void*), const char*, size_t, void*, int, StackType_t*, StaticTask_t*) {{
    return reinterpret_cast<TaskHandle_t>(0x1);
}}

struct AudioCodec {{
    int channels = 3;
    bool ref = true;
    int input_channels() const {{ return channels; }}
    bool input_reference() const {{ return ref; }}
}};

struct CustomWakeWord {{
    void OnWakeWordDetected(std::function<void(const std::string&)>) {{}}
    bool Initialize(AudioCodec*, srmodel_list_t*) {{ return true; }}
}};

{afe_config_prelude}

class AfeAudioEngine {{
public:
    enum class WakeDetector {{ kNone, kWakeNet, kMultiNet }};
    static constexpr unsigned kWakeWordEnabled = 1 << 0;
    static constexpr size_t kProcessingTaskStackSize = 4096;

    AudioCodec* codec_ = nullptr;
    srmodel_list_t* models_ = nullptr;
    bool owns_models_ = false;
    const esp_afe_sr_iface_t* afe_iface_ = nullptr;
    esp_afe_sr_data_t* afe_data_ = nullptr;
    EventGroupHandle_t event_group_ = nullptr;
    TaskHandle_t processing_task_ = nullptr;
    StaticTask_t* processing_task_buffer_ = nullptr;
    StackType_t* processing_task_stack_ = nullptr;
    int frame_samples_ = 0;
    WakeDetector wake_detector_ = WakeDetector::kNone;
    std::string wake_word_model_name_;
    std::string last_detected_wake_word_;
    std::unique_ptr<CustomWakeWord> custom_wake_word_;
    std::vector<std::string> wake_words_;
    std::vector<int16_t> output_buffer_;
    std::function<void(const std::string&)> wake_word_detected_callback_;

    ~AfeAudioEngine() {{
        std::free(processing_task_stack_);
        std::free(processing_task_buffer_);
    }}
    void UpdateActiveState() {{}}
    void ProcessingTask() {{}}
    bool Initialize(AudioCodec* codec, int frame_duration_ms, srmodel_list_t* models_list);
}};

{init_method}

int main() {{
    assert(ResolveAfeVadMode(0) == VAD_MODE_0);
    assert(ResolveAfeVadMode(1) == VAD_MODE_1);
    assert(ResolveAfeVadMode(2) == VAD_MODE_2);
    assert(ResolveAfeVadMode(3) == VAD_MODE_3);
    assert(ResolveAfeVadMode(4) == VAD_MODE_4);
    assert(ResolveAfeVadMode(-1) == VAD_MODE_0);
    assert(ResolveAfeVadMode(99) == VAD_MODE_0);

    AudioCodec codec;
    codec.channels = 3;
    codec.ref = true;
    AfeAudioEngine engine;
    assert(engine.Initialize(&codec, 60, nullptr));
    assert(g_captured_cfg.input_format == "MMR");
    assert(g_captured_cfg.aec_init == true);
    assert(g_captured_cfg.ns_init == EXPECTED_NS);
    assert(g_captured_cfg.agc_init == EXPECTED_AGC);
    assert(g_captured_cfg.vad_mode == EXPECTED_VAD);

    bool found_summary = false;
    for (const auto& line : info_logs) {{
        if (line.find("Initialized FD AFE, input_format: MMR") != std::string::npos) {{
            assert(line.find("aec: on") != std::string::npos);
            assert(line.find(EXPECTED_NS_STR) != std::string::npos);
            assert(line.find(EXPECTED_AGC_STR) != std::string::npos);
            assert(line.find(EXPECTED_VAD_STR) != std::string::npos);
            found_summary = true;
        }}
    }}
    assert(found_summary);
    return 0;
}}
"""
        # Case 1: Default Kconfig (none defined -> NS=off, AGC=off, VAD_MODE=0)
        compile_and_run(
            self,
            driver,
            extra_flags=(
                '-DCONFIG_USE_AUDIO_PROCESSOR=1',
                '-DEXPECTED_NS=false',
                '-DEXPECTED_AGC=false',
                '-DEXPECTED_VAD=VAD_MODE_0',
                '-DEXPECTED_NS_STR="ns: off"',
                '-DEXPECTED_AGC_STR="agc: off"',
                '-DEXPECTED_VAD_STR="vad_mode: 0"',
            ),
        )
        # Case 2: Enabled Kconfig (NS=y, AGC=y, VAD_MODE=3)
        compile_and_run(
            self,
            driver,
            extra_flags=(
                '-DCONFIG_USE_AUDIO_PROCESSOR=1',
                '-DCONFIG_AUDIO_AFE_NS_ENABLE=1',
                '-DCONFIG_AUDIO_AFE_AGC_ENABLE=1',
                '-DCONFIG_AUDIO_AFE_VAD_MODE=3',
                '-DEXPECTED_NS=true',
                '-DEXPECTED_AGC=true',
                '-DEXPECTED_VAD=VAD_MODE_3',
                '-DEXPECTED_NS_STR="ns: on"',
                '-DEXPECTED_AGC_STR="agc: on"',
                '-DEXPECTED_VAD_STR="vad_mode: 3"',
            ),
        )

    def test_multichannel_audio_testing_channel0_extraction(self):
        audio_cc = (ROOT / 'main/audio/audio_service.cc').read_text(encoding='utf8')
        extract_block = block(audio_cc, 'const int channels = codec_->input_channels();')
        code = f"""
#include <cassert>
#include <cstdint>
#include <vector>

struct Codec {{
    int ch = 1;
    int input_channels() const {{ return ch; }}
}};

struct Harness {{
    Codec codec;
    Codec* codec_ = &codec;
    std::vector<int16_t> run(int ch, std::vector<int16_t> data) {{
        codec.ch = ch;
        {extract_block}
        return data;
    }}
}};

int main() {{
    Harness h;
    // 1 channel: untouched
    auto mono = h.run(1, {{10, 20, 30, 40}});
    assert((mono == std::vector<int16_t>{{10, 20, 30, 40}}));

    // 2 channels (MR): stride 2
    auto two = h.run(2, {{10, 11, 20, 21, 30, 31}});
    assert((two == std::vector<int16_t>{{10, 20, 30}}));

    // 3 channels (MMR): stride 3
    auto three = h.run(3, {{100, 101, 102, 200, 201, 202, 300, 301, 302}});
    assert((three == std::vector<int16_t>{{100, 200, 300}}));

    // 3 channels (MMR) realistic 60ms@16kHz = 960 samples * 3ch = 2880 samples
    std::vector<int16_t> mmr_frame(960 * 3);
    for (int i = 0; i < 960; ++i) {{
        mmr_frame[i * 3 + 0] = static_cast<int16_t>(i);
        mmr_frame[i * 3 + 1] = static_cast<int16_t>(-i);
        mmr_frame[i * 3 + 2] = 777;
    }}
    auto mmr_out = h.run(3, mmr_frame);
    assert(mmr_out.size() == 960);
    for (int i = 0; i < 960; ++i) {{
        assert(mmr_out[i] == static_cast<int16_t>(i));
    }}

    // Boundary safety: empty and non-multiple tail sizes must never read out of bounds.
    assert(h.run(3, {{}}).empty());
    assert(h.run(3, {{42}}).empty());
    assert((h.run(3, {{1, 2, 3, 4, 5, 6, 7}}) == std::vector<int16_t>{{1, 4}}));

    // 4 channels: stride 4
    auto four = h.run(4, {{1, 2, 3, 4, 5, 6, 7, 8}});
    assert((four == std::vector<int16_t>{{1, 5}}));
    return 0;
}}
"""
        compile_and_run(self, code)

    def test_audio_output_task_underrun_drops_and_first_pcm_out(self):
        audio_cc = (ROOT / 'main/audio/audio_service.cc').read_text(encoding='utf8')
        output_task_fn = block(audio_cc, 'void AudioService::AudioOutputTask()')
        push_fn = block(audio_cc, 'bool AudioService::PushPacketToDecodeQueue(')
        set_tts_fn = block(audio_cc, 'void AudioService::SetTtsPlaybackActive(bool active)')
        cancel_tts_fn = block(audio_cc, 'void AudioService::CancelTtsPlayback()')
        reset_fn = block(audio_cc, 'void AudioService::ResetDecoder()')
        drained_fn = block(audio_cc, 'bool AudioService::IsPlaybackDrainedLocked() const')
        mark_drained_fn = block(audio_cc, 'bool AudioService::MarkPlaybackDrainedLocked()')

        code = f"""
#include <atomic>
#include <cassert>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

#define TAG "AudioServiceTest"
#define ESP_LOGW(...) ((void)0)
#define MAX_DECODE_PACKETS_IN_QUEUE 2
#define AUDIO_POWER_CHECK_INTERVAL_MS 1000

std::atomic<int64_t> g_now_us{{5000000}};
int64_t esp_timer_get_time() {{ return g_now_us.load(); }}
using esp_timer_handle_t = void*;
void esp_timer_stop(esp_timer_handle_t) {{}}
void esp_timer_start_periodic(esp_timer_handle_t, int64_t) {{}}
void esp_opus_dec_reset(void*) {{}}

struct AudioStreamPacket {{ int id = 0; }};
struct AudioTask {{
    std::vector<int16_t> pcm;
    uint32_t timestamp = 0;
    uint32_t playback_id = 0;
    uint32_t media_position_ms = 0;
}};
struct DebugStatistics {{
    uint32_t playback_count = 0;
}};
struct AudioServiceCallbacks {{
    std::function<void()> on_playback_drained;
    std::function<void(uint32_t, uint32_t)> on_playback_progress;
    std::function<void(int64_t)> on_first_pcm_out;
}};
struct AudioCodec {{
    bool out_en = true;
    std::mutex mu;
    std::condition_variable cv;
    int frames_output = 0;
    bool output_enabled() const {{ return out_en; }}
    void EnableOutput(bool e) {{ out_en = e; }}
    void OutputData(const std::vector<int16_t>&) {{
        std::lock_guard<std::mutex> lock(mu);
        ++frames_output;
        cv.notify_all();
    }}
    void WaitForOutputs(int target) {{
        std::unique_lock<std::mutex> lock(mu);
        cv.wait(lock, [&]() {{ return frames_output >= target; }});
    }}
}};

struct AudioService {{
    AudioCodec codec_inst;
    AudioCodec* codec_ = &codec_inst;
    AudioServiceCallbacks callbacks_;
    void* opus_decoder_ = nullptr;
    std::mutex decoder_mutex_;
    std::mutex audio_queue_mutex_;
    std::condition_variable audio_queue_cv_;
    std::deque<std::unique_ptr<AudioStreamPacket>> audio_decode_queue_;
    std::deque<AudioTask> audio_playback_queue_;
    std::deque<std::unique_ptr<AudioStreamPacket>> audio_testing_queue_;
    std::deque<uint32_t> timestamp_queue_;
    DebugStatistics debug_statistics_;
    esp_timer_handle_t audio_power_timer_ = nullptr;
    std::chrono::steady_clock::time_point last_output_time_;
    bool decode_in_flight_ = false;
    bool output_in_flight_ = false;
    bool playback_drained_notified_ = true;
    uint32_t playback_generation_ = 0;
    bool tts_playback_active_ = false;
    bool tts_frame_played_ = false;
    bool tts_playback_starved_ = false;
    std::atomic<bool> waiting_first_pcm_out_{{false}};
    std::atomic<uint32_t> playback_underrun_count_{{0}};
    std::atomic<uint32_t> decode_drop_count_{{0}};
    std::atomic<bool> service_stopped_{{false}};

    void AudioOutputTask();
    bool PushPacketToDecodeQueue(std::unique_ptr<AudioStreamPacket> packet, bool wait = false);
    void SetTtsPlaybackActive(bool active);
    void CancelTtsPlayback();
    void ResetDecoder();
    bool IsPlaybackDrainedLocked() const;
    bool MarkPlaybackDrainedLocked();
    uint32_t GetPlaybackUnderrunCount() const {{ return playback_underrun_count_.load(); }}
    uint32_t GetDecodeDropCount() const {{ return decode_drop_count_.load(); }}
}};

{output_task_fn}
{push_fn}
{set_tts_fn}
{cancel_tts_fn}
{reset_fn}
{drained_fn}
{mark_drained_fn}

int main() {{
    AudioService svc;
    std::vector<int64_t> first_pcm_timestamps;
    std::mutex cb_mu;
    std::condition_variable drained_cv;
    int drained_events = 0;

    svc.callbacks_.on_first_pcm_out = [&](int64_t ts) {{
        std::lock_guard<std::mutex> lock(cb_mu);
        first_pcm_timestamps.push_back(ts);
    }};
    svc.callbacks_.on_playback_drained = [&]() {{
        std::lock_guard<std::mutex> lock(cb_mu);
        ++drained_events;
        drained_cv.notify_all();
    }};

    auto push_playback = [&](uint32_t playback_id) {{
        std::lock_guard<std::mutex> lock(svc.audio_queue_mutex_);
        svc.playback_drained_notified_ = false;
        AudioTask t;
        t.playback_id = playback_id;
        t.pcm = {{1, 2, 3}};
        svc.audio_playback_queue_.push_back(std::move(t));
        svc.audio_queue_cv_.notify_all();
    }};
    auto wait_drained = [&](int expected_events) {{
        std::unique_lock<std::mutex> lock(cb_mu);
        drained_cv.wait(lock, [&]() {{ return drained_events >= expected_events; }});
    }};

    // 1. Decode queue drop counting when full & non-blocking.
    assert(svc.PushPacketToDecodeQueue(std::make_unique<AudioStreamPacket>()));
    assert(svc.PushPacketToDecodeQueue(std::make_unique<AudioStreamPacket>()));
    assert(!svc.PushPacketToDecodeQueue(std::make_unique<AudioStreamPacket>(), false));
    assert(!svc.PushPacketToDecodeQueue(std::make_unique<AudioStreamPacket>(), false));
    assert(svc.GetDecodeDropCount() == 2);
    svc.ResetDecoder();

    std::thread output_thread([&]() {{ svc.AudioOutputTask(); }});

    // 2. Notification frame (playback_id != 0) must NOT fire on_first_pcm_out or underrun.
    svc.SetTtsPlaybackActive(true);
    push_playback(42);
    svc.codec_inst.WaitForOutputs(1);
    wait_drained(1);
    assert(first_pcm_timestamps.empty());
    assert(svc.GetPlaybackUnderrunCount() == 0);

    // 3. Continuous TTS playback (frames 1 & 2 queued back-to-back): 1 first_pcm_out, 0 underruns.
    g_now_us.store(6123000);
    {{
        std::lock_guard<std::mutex> lock(svc.audio_queue_mutex_);
        svc.playback_drained_notified_ = false;
        svc.audio_playback_queue_.push_back(AudioTask{{{{1}}, 0, 0, 0}});
        svc.audio_playback_queue_.push_back(AudioTask{{{{2}}, 0, 0, 0}});
        svc.audio_queue_cv_.notify_all();
    }}
    svc.codec_inst.WaitForOutputs(3);
    wait_drained(2);  // Queue went empty after frame 2 while tts_playback_active_ == true.
    assert(first_pcm_timestamps.size() == 1 && first_pcm_timestamps[0] == 6123000);
    assert(svc.GetPlaybackUnderrunCount() == 0);

    // 4. Mid-stream recovery (frame 3 arrives after starvation): underrun increments to 1!
    push_playback(0);
    svc.codec_inst.WaitForOutputs(4);
    wait_drained(3);
    assert(first_pcm_timestamps.size() == 1);  // Only fires once per utterance.
    assert(svc.GetPlaybackUnderrunCount() == 1);

    // 5. Second mid-stream starvation + recovery (frame 4): underrun increments to 2!
    push_playback(0);
    svc.codec_inst.WaitForOutputs(5);
    wait_drained(4);
    assert(svc.GetPlaybackUnderrunCount() == 2);

    // 6. Normal end-of-utterance: tts stop clears active/starved -> NO false underrun.
    svc.SetTtsPlaybackActive(false);
    assert(svc.GetPlaybackUnderrunCount() == 2);

    // 7. Cancelled TTS before first PCM out disarms callback cleanly.
    svc.SetTtsPlaybackActive(true);
    svc.CancelTtsPlayback();
    push_playback(0);
    svc.codec_inst.WaitForOutputs(6);
    wait_drained(5);
    assert(first_pcm_timestamps.size() == 1);
    assert(svc.GetPlaybackUnderrunCount() == 2);

    // Stop output thread cleanly.
    svc.service_stopped_.store(true);
    svc.audio_queue_cv_.notify_all();
    output_thread.join();
    return 0;
}}
"""
        compile_and_run(self, code)

    def test_turn_latency_metrics_complete_interrupted_and_multiturn(self):
        app_cc = (ROOT / 'main/application.cc').read_text(encoding='utf8')
        methods = '\n'.join(
            block(app_cc, sig)
            for sig in (
                'uint32_t Application::BeginTts()',
                'void Application::ClearTtsBufferLocked()',
                'void Application::CancelTts()',
                'void Application::AbortSpeaking(AbortReason reason)',
                'void Application::StartListeningAudio()',
                'void Application::BeginTurnMetrics()',
                'void Application::MarkTurnChannelOpen()',
                'void Application::MarkTurnSpeechEnd(bool overwrite)',
                'void Application::MarkTurnFirstAudioRx()',
                'void Application::ResetTurnPlaybackMetrics()',
                'bool Application::IsTurnMetricsLogged() const',
                'void Application::LogTurnMetrics()',
            )
        )
        code = f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

#define TAG "TurnMetricsTest"
std::vector<std::string> info_logs;
#define ESP_LOGI(tag, fmt, ...) do {{ \\
    char buf[256]; \\
    std::snprintf(buf, sizeof(buf), fmt, ##__VA_ARGS__); \\
    info_logs.emplace_back(buf); \\
}} while (0)

int64_t g_now_us = 1000000;
int64_t esp_timer_get_time() {{ return g_now_us; }}

enum DeviceState {{ kDeviceStateIdle, kDeviceStateListening, kDeviceStateSpeaking }};
enum ListeningMode {{ kListeningModeAutoStop, kListeningModeManualStop, kListeningModeRealtime }};
enum AbortReason {{ kAbortReasonNone, kAbortReasonWakeWordDetected }};
namespace Lang::Sounds {{ constexpr int OGG_POPUP = 1; }}
struct AudioStreamPacket {{ int id = 0; }};

struct Protocol {{
    int start_listening_calls = 0;
    int abort_calls = 0;
    void SendStartListening(ListeningMode) {{ ++start_listening_calls; }}
    void SendAbortSpeaking(AbortReason) {{ ++abort_calls; }}
}};

struct AudioService {{
    uint32_t underruns = 0;
    uint32_t drops = 0;
    int cancel_tts_calls = 0;
    bool voice_processing = false;
    void EnableVoiceProcessing(bool v) {{ voice_processing = v; }}
    void PlaySound(int) {{}}
    void CancelTtsPlayback() {{ ++cancel_tts_calls; }}
    uint32_t GetPlaybackUnderrunCount() const {{ return underruns; }}
    uint32_t GetDecodeDropCount() const {{ return drops; }}
}};

struct Application {{
    struct TurnLatencyMetrics {{
        std::atomic<int64_t> wake_or_start_us{{0}};
        std::atomic<int64_t> channel_open_us{{0}};
        std::atomic<int64_t> speech_end_us{{0}};
        std::atomic<int64_t> first_audio_rx_us{{0}};
        std::atomic<int64_t> first_pcm_out_us{{0}};
        std::atomic<bool> logged{{false}};
    }};

    DeviceState state_ = kDeviceStateListening;
    ListeningMode listening_mode_ = kListeningModeAutoStop;
    bool aborted_ = false;
    bool play_popup_on_listening_ = false;
    std::unique_ptr<Protocol> protocol_ = std::make_unique<Protocol>();
    AudioService audio_service_;
    TurnLatencyMetrics turn_metrics_;

    std::mutex tts_buffer_mutex_;
    std::vector<std::unique_ptr<AudioStreamPacket>> pending_tts_packets_;
    uint32_t tts_epoch_ = 0;
    uint32_t tts_startup_drop_count_ = 0;
    bool tts_start_pending_ = false;
    bool tts_overflow_logged_ = false;
    bool tts_accepting_ = false;

    DeviceState GetDeviceState() const {{ return state_; }}
    void ConfigureWakeWordForListening() {{}}

    uint32_t BeginTts();
    void ClearTtsBufferLocked();
    void CancelTts();
    void AbortSpeaking(AbortReason reason);
    void StartListeningAudio();
    void BeginTurnMetrics();
    void MarkTurnChannelOpen();
    void MarkTurnSpeechEnd(bool overwrite);
    void MarkTurnFirstAudioRx();
    void ResetTurnPlaybackMetrics();
    bool IsTurnMetricsLogged() const;
    void LogTurnMetrics();
}};

{methods}

int main() {{
    Application app;

    // Scenario 1: Complete 5-stage turn with accurate ms deltas and underrun/drop totals.
    g_now_us = 10'000'000;
    app.BeginTurnMetrics();                // t = 10000ms
    g_now_us += 150'000;
    app.MarkTurnChannelOpen();             // t = 10150ms (open=150)
    g_now_us += 1'200'000;
    app.MarkTurnSpeechEnd(true);           // t = 11350ms (listen=1200)
    g_now_us += 50'000;
    app.MarkTurnSpeechEnd(false);          // must NOT overwrite earlier speech_end
    app.BeginTts();
    g_now_us += 250'000;                   // +300ms after speech_end
    app.MarkTurnFirstAudioRx();            // t = 11650ms (rx=300)
    g_now_us += 30'000;
    app.MarkTurnFirstAudioRx();            // must NOT overwrite first packet timestamp
    g_now_us += 50'000;                    // +80ms after first_audio_rx
    app.turn_metrics_.first_pcm_out_us.store(g_now_us);  // t = 11730ms (decode=80, e2e=380, total=1730)
    app.audio_service_.underruns = 2;
    app.audio_service_.drops = 1;
    app.tts_startup_drop_count_ = 3;
    app.LogTurnMetrics();
    app.LogTurnMetrics();                  // idempotent: logs once per turn
    assert(app.IsTurnMetricsLogged());
    assert(info_logs.size() == 1);
    assert(info_logs[0] ==
           "Turn latency(ms): open=150 listen=1200 rx=300 decode=80 e2e=380 total=1730 (underrun=2 drop=4)");

    // Scenario 2: Interrupted/aborted turn followed by a fresh turn — no stale timestamps leak!
    info_logs.clear();
    g_now_us = 20'000'000;
    app.BeginTurnMetrics();                // stale t = 20000ms
    g_now_us += 500'000;
    app.MarkTurnChannelOpen();             // stale t = 20500ms
    g_now_us += 1'000'000;
    app.MarkTurnSpeechEnd(true);           // stale t = 21500ms
    app.BeginTts();
    g_now_us += 400'000;
    app.MarkTurnFirstAudioRx();            // stale t = 21900ms
    // User barges in / aborts before first PCM out!
    app.AbortSpeaking(kAbortReasonWakeWordDetected);
    assert(app.audio_service_.cancel_tts_calls == 1);
    assert(!app.IsTurnMetricsLogged());

    // Next turn starts cleanly at t = 30000ms on an already-open channel.
    g_now_us = 30'000'000;
    app.BeginTurnMetrics();                // t = 30000ms
    app.MarkTurnChannelOpen();             // t = 30000ms (open=0)
    g_now_us += 800'000;
    app.MarkTurnSpeechEnd(true);           // t = 30800ms (listen=800)
    app.BeginTts();
    g_now_us += 120'000;
    app.MarkTurnFirstAudioRx();            // t = 30920ms (rx=120)
    g_now_us += 45'000;
    app.turn_metrics_.first_pcm_out_us.store(g_now_us);  // t = 30965ms (decode=45, e2e=165, total=965)
    app.LogTurnMetrics();
    assert(info_logs.size() == 2);         // "Abort speaking" + "Turn latency(ms)..."
    assert(info_logs[1] ==
           "Turn latency(ms): open=0 listen=800 rx=120 decode=45 e2e=165 total=965 (underrun=2 drop=4)");

    // Scenario 3: Superseded BeginTts() before playback clears stale first_audio_rx_us.
    info_logs.clear();
    g_now_us = 40'000'000;
    app.state_ = kDeviceStateListening;
    app.StartListeningAudio();             // resets logged Turn 2 -> Turn 3 starts at 40000ms, open=0
    assert(!app.IsTurnMetricsLogged());
    g_now_us += 600'000;
    app.MarkTurnSpeechEnd(true);           // t = 40600ms (listen=600)
    app.BeginTts();                        // TTS #1
    g_now_us += 100'000;
    app.MarkTurnFirstAudioRx();            // stale rx at 40700ms
    g_now_us += 100'000;
    app.BeginTts();                        // TTS #2 supersedes TTS #1 -> resets rx/pcm
    g_now_us += 50'000;                    // t = 40850ms (+250ms after speech_end)
    app.MarkTurnFirstAudioRx();            // rx=250
    g_now_us += 30'000;                    // t = 40880ms (decode=30, e2e=280, total=880)
    app.turn_metrics_.first_pcm_out_us.store(g_now_us);
    app.LogTurnMetrics();
    assert(info_logs.size() == 1);
    assert(info_logs[0] ==
           "Turn latency(ms): open=0 listen=600 rx=250 decode=30 e2e=280 total=880 (underrun=2 drop=4)");

    // Scenario 4: Server-initiated TTS after a logged turn without StartListeningAudio
    // clears prior turn's wake/open/speech_end so deltas report -1 instead of stale huge values.
    info_logs.clear();
    g_now_us = 50'000'000;
    app.BeginTts();
    g_now_us += 10'000;
    app.MarkTurnFirstAudioRx();
    g_now_us += 25'000;
    app.turn_metrics_.first_pcm_out_us.store(g_now_us);
    app.LogTurnMetrics();
    assert(info_logs.size() == 1);
    assert(info_logs[0] ==
           "Turn latency(ms): open=-1 listen=-1 rx=-1 decode=25 e2e=-1 total=-1 (underrun=2 drop=4)");
    return 0;
}}
"""
        compile_and_run(self, code)

    def test_preconnect_state_gate_cooldown_and_disconnect(self):
        app_cc = (ROOT / 'main/application.cc').read_text(encoding='utf8')
        preconnect_fn = block(app_cc, 'void Application::PreconnectAudioChannel()')
        handle_preconnect_fn = block(app_cc, 'void Application::HandlePreconnectAudioChannel()')
        connect_fn = block(app_cc, 'void Application::HandleNetworkConnectedEvent()')
        disconnect_fn = block(app_cc, 'void Application::HandleNetworkDisconnectedEvent()')
        advance_gen_fn = block(app_cc, 'void Application::AdvanceAudioSessionGeneration()')
        close_channel_fn = block(app_cc, 'void Application::CloseAudioChannel()')
        idle_timeout_block = block(
            app_cc,
            'if (preconnected_idle_channel_ && GetDeviceState() == kDeviceStateIdle && protocol_ &&',
        )

        code = f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <deque>
#include <functional>
#include <memory>

#define TAG "PreconnectTest"
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)

int64_t g_now_us = 1'000'000;
int64_t esp_timer_get_time() {{ return g_now_us; }}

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
    int status_bar_updates = 0;
    void UpdateStatusBar(bool) {{ ++status_bar_updates; }}
}};
struct Board {{
    Display display;
    static Board& GetInstance() {{
        static Board b;
        return b;
    }}
    Display* GetDisplay() {{ return &display; }}
}};

struct Protocol {{
    bool opened = false;
    bool open_succeeds = true;
    int open_calls = 0;
    int close_calls = 0;
    int64_t open_duration_us = 120'000;
    bool IsAudioChannelOpened() const {{ return opened; }}
    bool OpenAudioChannel() {{
        ++open_calls;
        g_now_us += open_duration_us;
        opened = open_succeeds;
        return opened;
    }}
    void CloseAudioChannel() {{
        ++close_calls;
        opened = false;
    }}
}};

struct Application {{
    static constexpr int64_t kPreconnectCooldownUs = 5 * 1000 * 1000;
    static constexpr int64_t kPreconnectFailureBackoffUs = 60 * 1000 * 1000;
    static constexpr int64_t kPreconnectIdleTimeoutUs = 30 * 1000 * 1000;

    DeviceState state_ = kDeviceStateIdle;
    bool network_connected_ = false;
    bool preconnected_idle_channel_ = false;
    int64_t preconnect_opened_us_ = 0;
    std::atomic<bool> preconnect_pending_{{false}};
    std::atomic<bool> preconnect_in_progress_{{false}};
    std::atomic<int64_t> preconnect_next_allowed_us_{{0}};
    std::atomic<uint32_t> audio_session_generation_{{0}};
    TaskHandle_t activation_task_handle_ = nullptr;
    std::unique_ptr<Protocol> protocol_;
    std::deque<std::function<void()>> scheduled_;

    DeviceState GetDeviceState() const {{ return state_; }}
    bool SetDeviceState(DeviceState s) {{ state_ = s; return true; }}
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

    void PreconnectAudioChannel();
    void HandlePreconnectAudioChannel();
    void HandleNetworkConnectedEvent();
    void HandleNetworkDisconnectedEvent();
    void AdvanceAudioSessionGeneration();
    void CloseAudioChannel();
    void CheckIdleTimeout() {{ {idle_timeout_block} }}
}};

{preconnect_fn}
{handle_preconnect_fn}
{connect_fn}
{disconnect_fn}
{advance_gen_fn}
{close_channel_fn}

int main() {{
    Application app;
    app.protocol_ = std::make_unique<Protocol>();

    // 1. Blocked when network is not ready.
    app.PreconnectAudioChannel();
    assert(app.scheduled_.size() == 1);
    app.Drain();
    assert(app.protocol_->open_calls == 0);
    assert(app.GetDeviceState() == kDeviceStateIdle);

    // 2. Blocked in every non-Idle state.
    app.network_connected_ = true;
    for (DeviceState s : {{kDeviceStateStarting, kDeviceStateWifiConfiguring,
                           kDeviceStateConnecting, kDeviceStateListening,
                           kDeviceStateSpeaking, kDeviceStateNotifying,
                           kDeviceStateUpgrading, kDeviceStateActivating,
                           kDeviceStateAudioTesting}}) {{
        app.state_ = s;
        app.PreconnectAudioChannel();
        app.Drain();
        assert(app.protocol_->open_calls == 0);
        assert(app.GetDeviceState() == s);
    }}

    // 3. Blocked in Idle when audio channel is already open.
    app.state_ = kDeviceStateIdle;
    app.protocol_->opened = true;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 0);
    assert(app.GetDeviceState() == kDeviceStateIdle);

    // 4. Allowed in Idle when network ready & channel closed; deduplicates rapid bursts & stays Idle.
    app.protocol_->opened = false;
    app.PreconnectAudioChannel();
    app.PreconnectAudioChannel();
    app.PreconnectAudioChannel();
    assert(app.scheduled_.size() == 1);
    app.Drain();
    assert(app.protocol_->open_calls == 1);
    assert(app.protocol_->opened);
    assert(app.preconnected_idle_channel_);
    assert(app.GetDeviceState() == kDeviceStateIdle);

    // 5. Idle timeout (30s) auto-closes unused preconnected channel so sleep is not blocked.
    g_now_us += 29'000'000;
    app.CheckIdleTimeout();
    assert(app.protocol_->opened && app.protocol_->close_calls == 0);
    g_now_us += 1'000'000;
    app.CheckIdleTimeout();
    assert(!app.protocol_->opened && !app.preconnected_idle_channel_ && app.protocol_->close_calls == 1);

    // 6. Cooldown (5s) blocks rapid retries after previous successful attempt.
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 2);  // >30s elapsed since prior success
    app.protocol_->opened = false;
    g_now_us += 2'000'000;  // +2s < 5s cooldown
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());
    assert(app.protocol_->open_calls == 2);

    // 7. After 5s cooldown, failed open arms 60s backoff and keeps state Idle.
    g_now_us += 4'000'000;  // total +6s >= 5s
    app.protocol_->open_succeeds = false;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 3);
    assert(!app.protocol_->opened);
    assert(app.GetDeviceState() == kDeviceStateIdle);
    g_now_us += 5'000'000;  // +5s < 60s failure backoff
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());
    g_now_us += 54'000'000;  // +59s < 60s failure backoff
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());

    // 8. After full 60s backoff, retry is allowed and success restores 5s cooldown.
    g_now_us += 1'000'000;  // +60s >= 60s
    app.protocol_->open_succeeds = true;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 4);
    assert(app.protocol_->opened && app.preconnected_idle_channel_);
    app.protocol_->opened = false;
    g_now_us += 5'000'000;  // +5s: normal cooldown after success
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 5);
    assert(app.protocol_->opened && app.preconnected_idle_channel_);

    // 9. Network disconnect closes open channel; failed attempt's 60s backoff is cleared on reconnect.
    app.HandleNetworkDisconnectedEvent();
    assert(!app.network_connected_);
    assert(!app.protocol_->opened);
    assert(!app.preconnected_idle_channel_);
    assert(app.protocol_->close_calls == 2);

    app.HandleNetworkConnectedEvent();
    assert(app.network_connected_);
    app.protocol_->open_succeeds = false;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 6);
    g_now_us += 1'000'000;  // +1s < 60s backoff
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());

    // Reconnect clears the 60s failure backoff immediately.
    app.HandleNetworkConnectedEvent();
    app.protocol_->open_succeeds = true;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 7);
    assert(app.protocol_->opened && app.preconnected_idle_channel_);
    return 0;
}}
"""
        compile_and_run(self, code)


if __name__ == '__main__':
    unittest.main()
