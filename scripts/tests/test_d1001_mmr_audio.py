"""Host C++ unit tests for ReTerminalD1001AudioCodec dual-mic MMR & MR deinterleaving."""
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BOARD_DIR = ROOT / "main/boards/seeed-studio/reterminal-d1001"
CODEC_SRC = BOARD_DIR / "reterminal_d1001_audio_codec.cc"

STUB_HEADERS = {
    "driver/gpio.h": r"""
#pragma once
#include <cstdint>
using gpio_num_t = int;
constexpr gpio_num_t GPIO_NUM_NC = -1;
constexpr gpio_num_t GPIO_NUM_3 = 3;
constexpr gpio_num_t GPIO_NUM_6 = 6;
constexpr gpio_num_t GPIO_NUM_7 = 7;
constexpr gpio_num_t GPIO_NUM_8 = 8;
constexpr gpio_num_t GPIO_NUM_9 = 9;
constexpr gpio_num_t GPIO_NUM_10 = 10;
constexpr gpio_num_t GPIO_NUM_11 = 11;
constexpr gpio_num_t GPIO_NUM_13 = 13;
constexpr gpio_num_t GPIO_NUM_14 = 14;
constexpr gpio_num_t GPIO_NUM_16 = 16;
constexpr gpio_num_t GPIO_NUM_20 = 20;
constexpr gpio_num_t GPIO_NUM_21 = 21;
constexpr gpio_num_t GPIO_NUM_26 = 26;
constexpr gpio_num_t GPIO_NUM_27 = 27;
constexpr gpio_num_t GPIO_NUM_28 = 28;
constexpr gpio_num_t GPIO_NUM_29 = 29;
constexpr gpio_num_t GPIO_NUM_30 = 30;
constexpr gpio_num_t GPIO_NUM_31 = 31;
constexpr gpio_num_t GPIO_NUM_32 = 32;
constexpr gpio_num_t GPIO_NUM_33 = 33;
constexpr gpio_num_t GPIO_NUM_37 = 37;
constexpr gpio_num_t GPIO_NUM_38 = 38;
using gpio_drive_cap_t = int;
constexpr gpio_drive_cap_t GPIO_DRIVE_CAP_1 = 1;
inline int gpio_set_drive_capability(gpio_num_t, gpio_drive_cap_t) { return 0; }
""",
    "driver/i2c_types.h": r"""
#pragma once
using i2c_port_t = int;
constexpr i2c_port_t I2C_NUM_0 = 0;
constexpr i2c_port_t I2C_NUM_1 = 1;
""",
    "driver/i2c_master.h": r"""
#pragma once
#include <driver/i2c_types.h>
using i2c_master_bus_handle_t = void*;
""",
    "driver/i2s_tdm.h": r"""
#pragma once
#include <cstdint>
#include <driver/gpio.h>

using esp_err_t = int;
constexpr esp_err_t ESP_OK = 0;
using i2s_chan_handle_t = void*;

constexpr int I2S_NUM_0 = 0;
constexpr int I2S_NUM_1 = 1;
constexpr int I2S_ROLE_MASTER = 0;
constexpr int I2S_CLK_SRC_DEFAULT = 0;
constexpr int I2S_MCLK_MULTIPLE_256 = 256;
constexpr int I2S_DATA_BIT_WIDTH_16BIT = 16;
constexpr int I2S_SLOT_BIT_WIDTH_AUTO = 0;
constexpr int I2S_SLOT_MODE_STEREO = 2;
constexpr int I2S_STD_SLOT_BOTH = 3;
constexpr int I2S_GPIO_UNUSED = -1;
constexpr int I2S_TDM_AUTO_WS_WIDTH = 0;
constexpr int I2S_TDM_AUTO_SLOT_NUM = 0;

enum i2s_tdm_slot_mask_t {
    I2S_TDM_SLOT0 = 1 << 0,
    I2S_TDM_SLOT1 = 1 << 1,
    I2S_TDM_SLOT2 = 1 << 2,
    I2S_TDM_SLOT3 = 1 << 3,
};

struct i2s_chan_config_t {
    int id;
    int role;
    uint32_t dma_desc_num;
    uint32_t dma_frame_num;
    bool auto_clear_after_cb;
    bool auto_clear_before_cb;
    int intr_priority;
};

struct i2s_std_clk_config_t {
    uint32_t sample_rate_hz;
    int clk_src;
    uint32_t ext_clk_freq_hz;
    int mclk_multiple;
};

struct i2s_std_slot_config_t {
    int data_bit_width;
    int slot_bit_width;
    int slot_mode;
    int slot_mask;
    int ws_width;
    bool ws_pol;
    bool bit_shift;
    bool left_align;
    bool big_endian;
    bool bit_order_lsb;
};

struct i2s_gpio_invert_t {
    bool mclk_inv;
    bool bclk_inv;
    bool ws_inv;
};

struct i2s_std_gpio_config_t {
    gpio_num_t mclk;
    gpio_num_t bclk;
    gpio_num_t ws;
    gpio_num_t dout;
    gpio_num_t din;
    i2s_gpio_invert_t invert_flags;
};

struct i2s_std_config_t {
    i2s_std_clk_config_t clk_cfg;
    i2s_std_slot_config_t slot_cfg;
    i2s_std_gpio_config_t gpio_cfg;
};

struct i2s_tdm_clk_config_t {
    uint32_t sample_rate_hz;
    int clk_src;
    uint32_t ext_clk_freq_hz;
    int mclk_multiple;
    int bclk_div;
};

struct i2s_tdm_slot_config_t {
    int data_bit_width;
    int slot_bit_width;
    int slot_mode;
    i2s_tdm_slot_mask_t slot_mask;
    int ws_width;
    bool ws_pol;
    bool bit_shift;
    bool left_align;
    bool big_endian;
    bool bit_order_lsb;
    bool skip_mask;
    int total_slot;
};

struct i2s_tdm_gpio_config_t {
    gpio_num_t mclk;
    gpio_num_t bclk;
    gpio_num_t ws;
    gpio_num_t dout;
    gpio_num_t din;
    i2s_gpio_invert_t invert_flags;
};

struct i2s_tdm_config_t {
    i2s_tdm_clk_config_t clk_cfg;
    i2s_tdm_slot_config_t slot_cfg;
    i2s_tdm_gpio_config_t gpio_cfg;
};

inline esp_err_t i2s_new_channel(const i2s_chan_config_t*, i2s_chan_handle_t* tx, i2s_chan_handle_t* rx) {
    static int tx_tok = 1, rx_tok = 2;
    if (tx) *tx = &tx_tok;
    if (rx) *rx = &rx_tok;
    return ESP_OK;
}
inline esp_err_t i2s_channel_init_std_mode(i2s_chan_handle_t, const i2s_std_config_t*) { return ESP_OK; }
inline esp_err_t i2s_channel_init_tdm_mode(i2s_chan_handle_t, const i2s_tdm_config_t*) { return ESP_OK; }
inline esp_err_t i2s_channel_enable(i2s_chan_handle_t) { return ESP_OK; }
""",
    "esp_log.h": r"""
#pragma once
#include <cassert>
#include <cstdarg>
#include <cstdio>
#include <string>
#include <vector>

namespace d1001_test {
inline std::vector<std::string> g_logs;
inline void RecordLog(const char* fmt, ...) {
    char buf[512];
    va_list args;
    va_start(args, fmt);
    std::vsnprintf(buf, sizeof(buf), fmt, args);
    va_end(args);
    g_logs.emplace_back(buf);
}
}  // namespace d1001_test

#define ESP_LOGI(tag, fmt, ...) d1001_test::RecordLog(fmt, ##__VA_ARGS__)
#define ESP_LOGW(tag, fmt, ...) d1001_test::RecordLog(fmt, ##__VA_ARGS__)
#define ESP_LOGE(tag, fmt, ...) d1001_test::RecordLog(fmt, ##__VA_ARGS__)
#define ESP_ERROR_CHECK(x) assert((x) == 0)
#define ESP_ERROR_CHECK_WITHOUT_ABORT(x) ((void)(x))
""",
    "audio/audio_codec.h": r"""
#pragma once
#include <cstdint>
#include <vector>
#include <driver/i2s_tdm.h>

#define AUDIO_CODEC_DMA_DESC_NUM 6
#define AUDIO_CODEC_DMA_FRAME_NUM 240

class AudioCodec {
public:
    AudioCodec() = default;
    virtual ~AudioCodec() = default;

    virtual void SetOutputVolume(int volume) { output_volume_ = volume; }
    virtual void EnableInput(bool enable) { input_enabled_ = enable; }
    virtual void EnableOutput(bool enable) { output_enabled_ = enable; }

    inline bool duplex() const { return duplex_; }
    inline bool input_reference() const { return input_reference_; }
    inline int input_sample_rate() const { return input_sample_rate_; }
    inline int output_sample_rate() const { return output_sample_rate_; }
    inline int input_channels() const { return input_channels_; }
    inline float input_gain() const { return input_gain_; }
    inline bool input_enabled() const { return input_enabled_; }
    inline bool output_enabled() const { return output_enabled_; }

    // Exposes protected virtual Read() to the host test harness without modifying production code.
    int TestRead(int16_t* dest, int samples) { return Read(dest, samples); }

protected:
    i2s_chan_handle_t tx_handle_ = nullptr;
    i2s_chan_handle_t rx_handle_ = nullptr;

    bool duplex_ = false;
    bool input_reference_ = false;
    bool input_enabled_ = false;
    bool output_enabled_ = false;
    int input_sample_rate_ = 0;
    int output_sample_rate_ = 0;
    int input_channels_ = 1;
    int output_channels_ = 1;
    int output_volume_ = 70;
    float input_gain_ = 0.0f;

    virtual int Read(int16_t* dest, int samples) = 0;
    virtual int Write(const int16_t* data, int samples) = 0;
};
""",
    "esp_codec_dev_defaults.h": r"""
#pragma once
#include <cstdint>
#include <driver/gpio.h>
#include <driver/i2c_types.h>
#include <driver/i2s_tdm.h>

struct audio_codec_data_if_t { int id; };
struct audio_codec_ctrl_if_t { int id; };
struct audio_codec_if_t { int id; };
struct audio_codec_gpio_if_t { int id; };

struct audio_codec_i2s_cfg_t {
    int port;
    i2s_chan_handle_t rx_handle;
    i2s_chan_handle_t tx_handle;
};

struct audio_codec_i2c_cfg_t {
    i2c_port_t port;
    uint16_t addr;
    void* bus_handle;
};

constexpr int ESP_CODEC_DEV_WORK_MODE_DAC = 2;

struct es8311_hw_gain_t {
    float pa_voltage;
    float codec_dac_voltage;
};

struct es8311_codec_cfg_t {
    const audio_codec_ctrl_if_t* ctrl_if;
    const audio_codec_gpio_if_t* gpio_if;
    int codec_mode;
    gpio_num_t pa_pin;
    bool use_mclk;
    es8311_hw_gain_t hw_gain;
};

constexpr uint8_t ES7210_SEL_MIC1 = 1 << 0;
constexpr uint8_t ES7210_SEL_MIC2 = 1 << 1;
constexpr uint8_t ES7210_SEL_MIC3 = 1 << 2;
constexpr uint8_t ES7210_SEL_MIC4 = 1 << 3;

struct es7210_codec_cfg_t {
    const audio_codec_ctrl_if_t* ctrl_if;
    uint8_t mic_selected;
};

namespace d1001_test {
inline uint8_t g_es7210_mic_selected = 0;
}

inline const audio_codec_data_if_t* audio_codec_new_i2s_data(const audio_codec_i2s_cfg_t*) {
    return new audio_codec_data_if_t{1};
}
inline const audio_codec_ctrl_if_t* audio_codec_new_i2c_ctrl(const audio_codec_i2c_cfg_t*) {
    return new audio_codec_ctrl_if_t{2};
}
inline const audio_codec_gpio_if_t* audio_codec_new_gpio() {
    return new audio_codec_gpio_if_t{3};
}
inline const audio_codec_if_t* es8311_codec_new(const es8311_codec_cfg_t*) {
    return new audio_codec_if_t{4};
}
inline const audio_codec_if_t* es7210_codec_new(const es7210_codec_cfg_t* cfg) {
    d1001_test::g_es7210_mic_selected = cfg->mic_selected;
    return new audio_codec_if_t{5};
}
inline void audio_codec_delete_codec_if(const audio_codec_if_t* p) { delete p; }
inline void audio_codec_delete_ctrl_if(const audio_codec_ctrl_if_t* p) { delete p; }
inline void audio_codec_delete_gpio_if(const audio_codec_gpio_if_t* p) { delete p; }
inline void audio_codec_delete_data_if(const audio_codec_data_if_t* p) { delete p; }
""",
    "esp_codec_dev.h": r"""
#pragma once
#include <cstdint>
#include <cstring>
#include <map>
#include <vector>
#include <esp_codec_dev_defaults.h>
#include <esp_log.h>

constexpr int ESP_CODEC_DEV_OK = 0;
constexpr int ESP_CODEC_DEV_DRV_ERR = -1;

constexpr int ESP_CODEC_DEV_TYPE_IN = 1;
constexpr int ESP_CODEC_DEV_TYPE_OUT = 2;

#define ESP_CODEC_DEV_MAKE_CHANNEL_MASK(ch) (static_cast<uint16_t>(1u << (ch)))

struct esp_codec_dev_cfg_t {
    int dev_type;
    const audio_codec_if_t* codec_if;
    const audio_codec_data_if_t* data_if;
};

struct esp_codec_dev_vol_map_t {
    int vol;
    float db_value;
};

struct esp_codec_dev_vol_curve_t {
    int count;
    esp_codec_dev_vol_map_t* vol_map;
};

struct esp_codec_dev_sample_info_t {
    uint8_t bits_per_sample;
    uint8_t channel;
    uint16_t channel_mask;
    uint32_t sample_rate;
    uint32_t mclk_multiple;
};

struct MockCodecDev {
    int dev_type;
};
using esp_codec_dev_handle_t = MockCodecDev*;

namespace d1001_test {
inline int g_input_open_calls = 0;
inline int g_input_close_calls = 0;
inline esp_codec_dev_sample_info_t g_last_input_fs = {};
inline std::map<uint16_t, float> g_channel_gains;

inline std::vector<int16_t> g_tdm_stream;
inline int g_read_return_code = ESP_CODEC_DEV_OK;
inline int g_read_calls = 0;
inline size_t g_last_read_bytes = 0;

inline void ResetMockState() {
    g_logs.clear();
    g_es7210_mic_selected = 0;
    g_input_open_calls = 0;
    g_input_close_calls = 0;
    g_last_input_fs = {};
    g_channel_gains.clear();
    g_tdm_stream.clear();
    g_read_return_code = ESP_CODEC_DEV_OK;
    g_read_calls = 0;
    g_last_read_bytes = 0;
}
}  // namespace d1001_test

inline esp_codec_dev_handle_t esp_codec_dev_new(const esp_codec_dev_cfg_t* cfg) {
    return new MockCodecDev{cfg->dev_type};
}
inline void esp_codec_dev_delete(esp_codec_dev_handle_t h) { delete h; }
inline int esp_codec_dev_set_vol_curve(esp_codec_dev_handle_t, const esp_codec_dev_vol_curve_t*) {
    return ESP_CODEC_DEV_OK;
}
inline int esp_codec_dev_set_out_vol(esp_codec_dev_handle_t, int) { return ESP_CODEC_DEV_OK; }
inline int esp_codec_dev_open(esp_codec_dev_handle_t h, const esp_codec_dev_sample_info_t* fs) {
    if (h && h->dev_type == ESP_CODEC_DEV_TYPE_IN && fs) {
        ++d1001_test::g_input_open_calls;
        d1001_test::g_last_input_fs = *fs;
    }
    return ESP_CODEC_DEV_OK;
}
inline int esp_codec_dev_close(esp_codec_dev_handle_t h) {
    if (h && h->dev_type == ESP_CODEC_DEV_TYPE_IN) {
        ++d1001_test::g_input_close_calls;
    }
    return ESP_CODEC_DEV_OK;
}
inline int esp_codec_dev_set_in_channel_gain(esp_codec_dev_handle_t h, uint16_t channel_mask,
                                             float db) {
    if (h && h->dev_type == ESP_CODEC_DEV_TYPE_IN) {
        d1001_test::g_channel_gains[channel_mask] = db;
    }
    return ESP_CODEC_DEV_OK;
}
inline int esp_codec_dev_read(esp_codec_dev_handle_t, void* data, int len) {
    ++d1001_test::g_read_calls;
    d1001_test::g_last_read_bytes = static_cast<size_t>(len);
    if (d1001_test::g_read_return_code != ESP_CODEC_DEV_OK) {
        return d1001_test::g_read_return_code;
    }
    const size_t avail = d1001_test::g_tdm_stream.size() * sizeof(int16_t);
    if (avail < static_cast<size_t>(len)) {
        return ESP_CODEC_DEV_DRV_ERR;
    }
    std::memcpy(data, d1001_test::g_tdm_stream.data(), static_cast<size_t>(len));
    return ESP_CODEC_DEV_OK;
}
inline int esp_codec_dev_write(esp_codec_dev_handle_t, void*, int) { return ESP_CODEC_DEV_OK; }
""",
}

HARNESS_CPP = r"""
#include "reterminal_d1001_audio_codec.h"

#include <cassert>
#include <cmath>
#include <cstdint>
#include <string>
#include <vector>

namespace {

bool LogsContain(const std::string& needle) {
    for (const auto& line : d1001_test::g_logs) {
        if (line.find(needle) != std::string::npos) {
            return true;
        }
    }
    return false;
}

std::vector<int16_t> MakeSyntheticTdm4(int frames) {
    // 4-slot ES7210 TDM wire layout: [M1_i, REF_i, M2_i, 0]
    std::vector<int16_t> tdm(static_cast<size_t>(frames) * 4);
    for (int i = 0; i < frames; ++i) {
        tdm[4 * i + 0] = static_cast<int16_t>(1000 + i);      // slot 0: Mic1
        tdm[4 * i + 1] = static_cast<int16_t>(-20000 + i);    // slot 1: DAC loopback Ref
        tdm[4 * i + 2] = static_cast<int16_t>(5000 + i * 2);  // slot 2: Mic2
        tdm[4 * i + 3] = 0;                                   // slot 3: unused
    }
    return tdm;
}

void TestDeinterleave() {
    d1001_test::ResetMockState();
    ReTerminalD1001AudioCodec codec(nullptr, AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE);
    assert(codec.input_reference());

#if D1001_ENABLE_DUAL_MIC_MMR
    assert(codec.input_channels() == 3);
    assert(LogsContain("mode=MMR, ch=3"));
#else
    assert(codec.input_channels() == 2);
    assert(LogsContain("mode=MR, ch=2"));
#endif

    codec.EnableInput(true);

    // Exercise both a small chunk and a chunk larger than AUDIO_CODEC_DMA_FRAME_NUM (240)
    // to verify rx_buf_ dynamic resize as well as exact channel mapping.
    for (int frames : {8, 320}) {
        d1001_test::g_tdm_stream = MakeSyntheticTdm4(frames);
        d1001_test::g_read_return_code = ESP_CODEC_DEV_OK;
        d1001_test::g_read_calls = 0;

        const int channels = codec.input_channels();
        const int samples = frames * channels;
        std::vector<int16_t> out(static_cast<size_t>(samples), 0x5555);
        int read_samples = codec.TestRead(out.data(), samples);
        assert(read_samples == samples);
        assert(d1001_test::g_read_calls == 1);
        assert(d1001_test::g_last_read_bytes == static_cast<size_t>(frames) * 4 * sizeof(int16_t));

        for (int i = 0; i < frames; ++i) {
            const int16_t m1 = static_cast<int16_t>(1000 + i);
            const int16_t ref = static_cast<int16_t>(-20000 + i);
#if D1001_ENABLE_DUAL_MIC_MMR
            const int16_t m2 = static_cast<int16_t>(5000 + i * 2);
            // Strict "MMR" order: [M1, M2, REF]
            assert(out[3 * i + 0] == m1);
            assert(out[3 * i + 1] == m2);
            assert(out[3 * i + 2] == ref);
#else
            // Strict "MR" order: [M1, REF]
            assert(out[2 * i + 0] == m1);
            assert(out[2 * i + 1] == ref);
#endif
        }
    }

    // Non-multiple sample count must return only complete frames * input_channels_
    // and never touch trailing elements beyond frames * input_channels_.
    {
        const int channels = codec.input_channels();
        const int req_samples = 3 * channels + 1;
        d1001_test::g_tdm_stream = MakeSyntheticTdm4(4);
        std::vector<int16_t> out(static_cast<size_t>(req_samples), 0x7777);
        int read_samples = codec.TestRead(out.data(), req_samples);
        assert(read_samples == 3 * channels);
        assert(out.back() == 0x7777);
    }
}

void TestBoundaryConditions() {
    d1001_test::ResetMockState();
    ReTerminalD1001AudioCodec codec(nullptr, AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE);
    const int channels = codec.input_channels();
    d1001_test::g_tdm_stream = MakeSyntheticTdm4(8);

    // 1. input_enabled_ == false before EnableInput(true)
    {
        std::vector<int16_t> out(static_cast<size_t>(channels) * 4, 0x1234);
        assert(!codec.input_enabled());
        assert(codec.TestRead(out.data(), static_cast<int>(out.size())) == 0);
        assert(d1001_test::g_read_calls == 0);
        for (int16_t v : out) assert(v == 0x1234);
    }

    codec.EnableInput(true);

    // 2. samples <= 0 and 0 < samples < input_channels_
    for (int bad_samples = -1; bad_samples < channels; ++bad_samples) {
        std::vector<int16_t> out(8, 0x2345);
        d1001_test::g_read_calls = 0;
        assert(codec.TestRead(out.data(), bad_samples) == 0);
        assert(d1001_test::g_read_calls == 0);
        for (int16_t v : out) assert(v == 0x2345);
    }

    // 3. esp_codec_dev_read failure returns 0 without corrupting dest
    {
        std::vector<int16_t> out(static_cast<size_t>(channels) * 4, 0x3456);
        d1001_test::g_read_return_code = ESP_CODEC_DEV_DRV_ERR;
        d1001_test::g_read_calls = 0;
        assert(codec.TestRead(out.data(), static_cast<int>(out.size())) == 0);
        assert(d1001_test::g_read_calls == 1);
        for (int16_t v : out) assert(v == 0x3456);
    }

    // 4. input_enabled_ == false again after EnableInput(false)
    codec.EnableInput(false);
    {
        std::vector<int16_t> out(static_cast<size_t>(channels) * 4, 0x4567);
        d1001_test::g_read_return_code = ESP_CODEC_DEV_OK;
        d1001_test::g_read_calls = 0;
        assert(!codec.input_enabled());
        assert(codec.TestRead(out.data(), static_cast<int>(out.size())) == 0);
        assert(d1001_test::g_read_calls == 0);
        for (int16_t v : out) assert(v == 0x4567);
    }
}

void TestEs7210ChannelMaskAndGains() {
    d1001_test::ResetMockState();
    ReTerminalD1001AudioCodec codec(nullptr, AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE);

    // All 4 ES7210 MIC inputs must be selected so TDM4 mode is active.
    const uint8_t expected_mics =
        ES7210_SEL_MIC1 | ES7210_SEL_MIC2 | ES7210_SEL_MIC3 | ES7210_SEL_MIC4;
    assert(d1001_test::g_es7210_mic_selected == expected_mics);

    codec.EnableInput(true);
    assert(d1001_test::g_input_open_calls == 1);
    assert(d1001_test::g_last_input_fs.bits_per_sample == 16);
    assert(d1001_test::g_last_input_fs.channel == 4);
    assert(d1001_test::g_last_input_fs.sample_rate == AUDIO_INPUT_SAMPLE_RATE);

    const uint16_t expected_tdm_mask = ESP_CODEC_DEV_MAKE_CHANNEL_MASK(0) |
                                       ESP_CODEC_DEV_MAKE_CHANNEL_MASK(1) |
                                       ESP_CODEC_DEV_MAKE_CHANNEL_MASK(2) |
                                       ESP_CODEC_DEV_MAKE_CHANNEL_MASK(3);
    assert(d1001_test::g_last_input_fs.channel_mask == expected_tdm_mask);

    // ES7210 gain masks map to physical MIC1..MIC4:
    //   MASK(0) = MIC1 (TDM slot 0, Mic1) -> input_gain_ (AUDIO_MIC_GAIN)
    //   MASK(1) = MIC2 (TDM slot 2, Mic2) -> input_gain_ (AUDIO_MIC_GAIN)
    //   MASK(2) = MIC3 (TDM slot 1, DAC loopback Ref) -> AUDIO_REF_GAIN (<= 0 dB to avoid clipping)
    //   MASK(3) = MIC4 (TDM slot 3, unused) -> 0 dB
    assert(d1001_test::g_channel_gains.count(ESP_CODEC_DEV_MAKE_CHANNEL_MASK(0)) == 1);
    assert(d1001_test::g_channel_gains.count(ESP_CODEC_DEV_MAKE_CHANNEL_MASK(1)) == 1);
    assert(d1001_test::g_channel_gains.count(ESP_CODEC_DEV_MAKE_CHANNEL_MASK(2)) == 1);
    assert(d1001_test::g_channel_gains.count(ESP_CODEC_DEV_MAKE_CHANNEL_MASK(3)) == 1);

    const float mic1_gain = d1001_test::g_channel_gains[ESP_CODEC_DEV_MAKE_CHANNEL_MASK(0)];
    const float mic2_gain = d1001_test::g_channel_gains[ESP_CODEC_DEV_MAKE_CHANNEL_MASK(1)];
    const float ref_gain = d1001_test::g_channel_gains[ESP_CODEC_DEV_MAKE_CHANNEL_MASK(2)];
    const float unused_gain = d1001_test::g_channel_gains[ESP_CODEC_DEV_MAKE_CHANNEL_MASK(3)];

    assert(std::fabs(mic1_gain - AUDIO_MIC_GAIN) < 1e-3f);
    assert(std::fabs(mic2_gain - AUDIO_MIC_GAIN) < 1e-3f);
    assert(std::fabs(ref_gain - AUDIO_REF_GAIN) < 1e-3f);
    assert(ref_gain <= 0.0f);
    assert(std::fabs(unused_gain - 0.0f) < 1e-3f);

    // Repeated EnableInput(true) is a no-op; EnableInput(false) closes once.
    codec.EnableInput(true);
    assert(d1001_test::g_input_open_calls == 1);
    codec.EnableInput(false);
    assert(d1001_test::g_input_close_calls == 1);
}

}  // namespace

int main(int argc, char** argv) {
    assert(argc == 2);
    const std::string test = argv[1];
    if (test == "deinterleave") {
        TestDeinterleave();
        return 0;
    }
    if (test == "boundaries") {
        TestBoundaryConditions();
        return 0;
    }
    if (test == "gains") {
        TestEs7210ChannelMaskAndGains();
        return 0;
    }
    assert(false && "unknown test case");
    return 1;
}
"""


@unittest.skipUnless(shutil.which("g++") or shutil.which("c++"), "requires a host C++ compiler")
class D1001MmrAudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        tmp_path = pathlib.Path(cls.tmp.name)

        stub_dir = tmp_path / "stubs"
        for rel_path, content in STUB_HEADERS.items():
            target = stub_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        harness_path = tmp_path / "harness.cc"
        harness_path.write_text(HARNESS_CPP, encoding="utf-8")

        compiler = shutil.which("g++") or shutil.which("c++")
        cls.bin_mmr = str(tmp_path / "test_d1001_mmr")
        cls.bin_mr = str(tmp_path / "test_d1001_mr")

        common_flags = [
            compiler,
            "-std=c++23",
            "-Wall",
            "-Wextra",
            "-fsanitize=undefined",
            "-fno-sanitize-recover=undefined",
            f"-I{stub_dir}",
            f"-I{BOARD_DIR}",
            str(CODEC_SRC),
            str(harness_path),
        ]

        # Default build: exercises the default D1001_ENABLE_DUAL_MIC_MMR == 1 from config.h.
        subprocess.run([*common_flags, "-o", cls.bin_mmr], check=True)
        # Fallback build: exercises D1001_ENABLE_DUAL_MIC_MMR == 0 ("MR" 2-channel mode).
        subprocess.run(
            [*common_flags, "-DD1001_ENABLE_DUAL_MIC_MMR=0", "-o", cls.bin_mr],
            check=True,
        )

    def test_mmr_default_deinterleaves_mic1_mic2_ref(self):
        subprocess.run([self.bin_mmr, "deinterleave"], check=True)

    def test_mr_fallback_deinterleaves_mic1_ref(self):
        subprocess.run([self.bin_mr, "deinterleave"], check=True)

    def test_read_boundary_conditions_mmr_and_mr(self):
        subprocess.run([self.bin_mmr, "boundaries"], check=True)
        subprocess.run([self.bin_mr, "boundaries"], check=True)

    def test_es7210_enable_input_channel_mask_and_gains(self):
        subprocess.run([self.bin_mmr, "gains"], check=True)
        subprocess.run([self.bin_mr, "gains"], check=True)


if __name__ == "__main__":
    unittest.main()
