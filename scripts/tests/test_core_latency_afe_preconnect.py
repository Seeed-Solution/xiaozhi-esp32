"""Host-side unit tests for 5-stage latency metrics, AFE Kconfig, multichannel audio test, and preconnect."""

import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import sys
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


def compile_and_run(test_case, code):
    if not shutil.which('c++') and not importlib.util.find_spec('ziglang'):
        test_case.skipTest('requires c++ or ziglang')
    compiler = (
        [shutil.which('c++')]
        if shutil.which('c++')
        else [sys.executable, '-m', 'ziglang', 'c++']
    )
    with tempfile.TemporaryDirectory() as directory:
        src = Path(directory) / 'test.cc'
        exe = src.with_suffix('.exe')
        src.write_text(code, encoding='utf8')
        compiled = subprocess.run(
            [*compiler, '-std=c++17', str(src), '-o', str(exe)],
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

    def test_afe_vad_mode_resolver_and_startup_log(self):
        afe_cc = (ROOT / 'main/audio/engines/afe_audio_engine.cc').read_text(encoding='utf8')
        for token in (
            'CONFIG_AUDIO_AFE_NS_ENABLE',
            'CONFIG_AUDIO_AFE_AGC_ENABLE',
            'CONFIG_AUDIO_AFE_VAD_MODE',
            'input_format:',
            'aec:',
            'ns:',
            'agc:',
            'vad_mode:',
        ):
            self.assertIn(token, afe_cc)

        resolver = block(afe_cc, 'static vad_mode_t ResolveAfeVadMode(int mode)')
        code = f"""
#include <cassert>
enum vad_mode_t {{ VAD_MODE_0 = 0, VAD_MODE_1 = 1, VAD_MODE_2 = 2, VAD_MODE_3 = 3, VAD_MODE_4 = 4 }};
{resolver}
int main() {{
    assert(ResolveAfeVadMode(0) == VAD_MODE_0);
    assert(ResolveAfeVadMode(1) == VAD_MODE_1);
    assert(ResolveAfeVadMode(2) == VAD_MODE_2);
    assert(ResolveAfeVadMode(3) == VAD_MODE_3);
    assert(ResolveAfeVadMode(4) == VAD_MODE_4);
    assert(ResolveAfeVadMode(-1) == VAD_MODE_0);
    assert(ResolveAfeVadMode(99) == VAD_MODE_0);
    return 0;
}}
"""
        compile_and_run(self, code)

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
    // 4 channels: stride 4
    auto four = h.run(4, {{1, 2, 3, 4, 5, 6, 7, 8}});
    assert((four == std::vector<int16_t>{{1, 5}}));
    return 0;
}}
"""
        compile_and_run(self, code)

    def test_audio_service_decode_drop_and_tts_underrun_tracking(self):
        audio_cc = (ROOT / 'main/audio/audio_service.cc').read_text(encoding='utf8')
        push_fn = block(audio_cc, 'bool AudioService::PushPacketToDecodeQueue(')
        set_tts_fn = block(audio_cc, 'void AudioService::SetTtsPlaybackActive(bool active)')
        cancel_tts_fn = block(audio_cc, 'void AudioService::CancelTtsPlayback()')
        code = f"""
#include <atomic>
#include <cassert>
#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#define MAX_DECODE_PACKETS_IN_QUEUE 2
struct AudioStreamPacket {{ int id = 0; }};
struct Cv {{
    void notify_all() {{}}
    template <typename L, typename P> void wait(L&, P p) {{ assert(p()); }}
}};
struct AudioService {{
    std::mutex audio_queue_mutex_;
    Cv audio_queue_cv_;
    std::deque<std::unique_ptr<AudioStreamPacket>> audio_decode_queue_;
    std::atomic<bool> service_stopped_{{false}};
    uint32_t playback_generation_ = 0;
    bool playback_drained_notified_ = true;
    bool tts_playback_active_ = false;
    bool tts_frame_played_ = false;
    bool tts_playback_starved_ = false;
    std::atomic<bool> waiting_first_pcm_out_{{false}};
    std::atomic<uint32_t> playback_underrun_count_{{0}};
    std::atomic<uint32_t> decode_drop_count_{{0}};

    bool PushPacketToDecodeQueue(std::unique_ptr<AudioStreamPacket> packet, bool wait = false);
    void SetTtsPlaybackActive(bool active);
    void CancelTtsPlayback();
}};
{push_fn}
{set_tts_fn}
{cancel_tts_fn}
int main() {{
    AudioService svc;
    assert(svc.PushPacketToDecodeQueue(std::make_unique<AudioStreamPacket>()));
    assert(svc.PushPacketToDecodeQueue(std::make_unique<AudioStreamPacket>()));
    assert(!svc.PushPacketToDecodeQueue(std::make_unique<AudioStreamPacket>(), false));
    assert(svc.decode_drop_count_.load() == 1);
    assert(!svc.PushPacketToDecodeQueue(std::make_unique<AudioStreamPacket>(), false));
    assert(svc.decode_drop_count_.load() == 2);

    svc.SetTtsPlaybackActive(true);
    assert(svc.tts_playback_active_ && svc.waiting_first_pcm_out_.load());
    assert(!svc.tts_frame_played_ && !svc.tts_playback_starved_);

    // Stopping active TTS keeps waiting_first_pcm_out_ armed for short utterances.
    svc.tts_playback_starved_ = true;
    svc.SetTtsPlaybackActive(false);
    assert(!svc.tts_playback_active_ && !svc.tts_playback_starved_);
    assert(svc.waiting_first_pcm_out_.load());

    // Cancelling TTS disarms everything.
    svc.CancelTtsPlayback();
    assert(!svc.tts_playback_active_ && !svc.waiting_first_pcm_out_.load());
    return 0;
}}
"""
        compile_and_run(self, code)

    def test_turn_latency_metrics_and_preconnect_debounce(self):
        app_cc = (ROOT / 'main/application.cc').read_text(encoding='utf8')
        methods = '\n'.join(
            block(app_cc, sig)
            for sig in (
                'void Application::PreconnectAudioChannel()',
                'void Application::HandlePreconnectAudioChannel()',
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
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

#define TAG "AppTest"
std::vector<std::string> info_logs;
#define ESP_LOGI(tag, fmt, ...) do {{ \\
    char buf[256]; \\
    std::snprintf(buf, sizeof(buf), fmt, ##__VA_ARGS__); \\
    info_logs.emplace_back(buf); \\
}} while (0)
#define ESP_LOGW(...) ((void)0)

int64_t g_now_us = 1000000;
int64_t esp_timer_get_time() {{ return g_now_us; }}

enum DeviceState {{
    kDeviceStateIdle,
    kDeviceStateConnecting,
    kDeviceStateListening,
    kDeviceStateSpeaking,
}};

struct Protocol {{
    bool opened = false;
    bool open_succeeds = true;
    int open_calls = 0;
    int64_t open_duration_us = 120000;
    bool IsAudioChannelOpened() const {{ return opened; }}
    bool OpenAudioChannel() {{
        ++open_calls;
        g_now_us += open_duration_us;
        opened = open_succeeds;
        return opened;
    }}
}};

struct AudioService {{
    uint32_t underruns = 0;
    uint32_t drops = 0;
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
    static constexpr int64_t kPreconnectCooldownUs = 5 * 1000 * 1000;

    DeviceState state_ = kDeviceStateIdle;
    bool network_connected_ = false;
    bool preconnected_idle_channel_ = false;
    int64_t preconnect_opened_us_ = 0;
    std::atomic<bool> preconnect_pending_{{false}};
    std::atomic<bool> preconnect_in_progress_{{false}};
    std::atomic<int64_t> last_preconnect_us_{{0}};
    TurnLatencyMetrics turn_metrics_;
    std::mutex tts_buffer_mutex_;
    uint32_t tts_startup_drop_count_ = 0;
    std::unique_ptr<Protocol> protocol_;
    AudioService audio_service_;
    std::deque<std::function<void()>> scheduled_;

    DeviceState GetDeviceState() const {{ return state_; }}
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
    app.protocol_ = std::make_unique<Protocol>();

    // 1. Preconnect skipped when network is disconnected.
    app.PreconnectAudioChannel();
    assert(app.scheduled_.size() == 1);
    app.Drain();
    assert(app.protocol_->open_calls == 0);
    assert(app.GetDeviceState() == kDeviceStateIdle);

    // 2. Preconnect skipped when not idle.
    app.network_connected_ = true;
    app.state_ = kDeviceStateListening;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 0);

    // 3. Preconnect succeeds in Idle, stays Idle, deduplicates rapid calls.
    app.state_ = kDeviceStateIdle;
    app.PreconnectAudioChannel();
    app.PreconnectAudioChannel();  // deduplicated by preconnect_pending_
    assert(app.scheduled_.size() == 1);
    app.Drain();
    assert(app.protocol_->open_calls == 1);
    assert(app.protocol_->opened);
    assert(app.preconnected_idle_channel_);
    assert(app.GetDeviceState() == kDeviceStateIdle);

    // 4. Cooldown blocks immediate re-preconnect after channel closes.
    app.protocol_->opened = false;
    g_now_us += 2000000;  // +2s < 5s cooldown
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());
    assert(app.protocol_->open_calls == 1);

    // 5. After 5s cooldown, preconnect runs again; failed open still starts cooldown.
    g_now_us += 4000000;  // total +6s >= 5s
    app.protocol_->open_succeeds = false;
    app.PreconnectAudioChannel();
    app.Drain();
    assert(app.protocol_->open_calls == 2);
    assert(!app.protocol_->opened);
    g_now_us += 1000000;  // +1s < 5s
    app.PreconnectAudioChannel();
    assert(app.scheduled_.empty());

    // 6. 5-stage latency tracking & summary log.
    info_logs.clear();
    g_now_us = 10000000;
    app.BeginTurnMetrics();              // t = 10000ms
    g_now_us += 150000;                  // +150ms
    app.MarkTurnChannelOpen();           // t = 10150ms (open=150)
    g_now_us += 1200000;                 // +1200ms
    app.MarkTurnSpeechEnd(true);         // t = 11350ms (listen=1200)
    g_now_us += 50000;                   // +50ms
    app.MarkTurnSpeechEnd(false);        // must NOT overwrite earlier speech_end
    g_now_us += 250000;                  // total +300ms after speech_end
    app.MarkTurnFirstAudioRx();          // t = 11650ms (rx=300)
    g_now_us += 40000;
    app.MarkTurnFirstAudioRx();          // must NOT overwrite first_audio_rx
    g_now_us += 40000;                   // total +80ms after first_audio_rx
    app.turn_metrics_.first_pcm_out_us.store(g_now_us);  // t = 11730ms (decode=80, e2e=380, total=1730)
    app.audio_service_.underruns = 2;
    app.audio_service_.drops = 1;
    app.tts_startup_drop_count_ = 3;
    app.LogTurnMetrics();
    app.LogTurnMetrics();  // idempotent: logs once per turn
    assert(app.IsTurnMetricsLogged());
    assert(info_logs.size() == 1);
    assert(info_logs[0] ==
           "Turn latency(ms): open=150 listen=1200 rx=300 decode=80 e2e=380 total=1730 (underrun=2 drop=4)");

    // 7. ResetTurnPlaybackMetrics clears prior turn when already logged.
    app.ResetTurnPlaybackMetrics();
    assert(!app.IsTurnMetricsLogged());
    assert(app.turn_metrics_.wake_or_start_us.load() == 0);
    assert(app.turn_metrics_.first_audio_rx_us.load() == 0);
    assert(app.turn_metrics_.first_pcm_out_us.load() == 0);
    return 0;
}}
"""
        compile_and_run(self, code)


if __name__ == '__main__':
    unittest.main()
