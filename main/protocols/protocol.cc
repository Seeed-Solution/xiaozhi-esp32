#include "protocol.h"
#include "assets.h"
#include "board.h"

#include <esp_log.h>

#define TAG "Protocol"

void Protocol::AddClientCapabilities(cJSON* root, bool include_text_font) {
    auto capability = Assets::GetInstance().text_font_capability();
    auto features = cJSON_AddObjectToObject(root, "features");
    if (features == nullptr) {
        return;
    }
    cJSON_AddBoolToObject(features, "mcp", true);
    cJSON_AddBoolToObject(features, "mcp_20260728", true);
    cJSON_AddBoolToObject(features, "udp_probe", true);
#if CONFIG_USE_SERVER_AEC
    cJSON_AddBoolToObject(features, "aec", true);
#else
    cJSON_AddBoolToObject(features, "aec", false);
#endif
    cJSON_AddBoolToObject(features, "glyph_push", capability.glyph_push);
    cJSON_AddBoolToObject(features, "ui_selector", Board::GetInstance().HasUiSelector());

    auto language = Board::GetInstance().GetLanguageCode();
    if (!language.empty() && cJSON_GetObjectItemCaseSensitive(root, "language") == nullptr) {
        cJSON_AddStringToObject(root, "language", language.c_str());
    }

    if (!include_text_font || !capability.glyph_push) {
        return;
    }
    auto font = cJSON_AddObjectToObject(root, "text_font");
    if (font == nullptr) {
        return;
    }
    cJSON_AddStringToObject(font, "bundle", capability.bundle.c_str());
    cJSON_AddStringToObject(font, "charset", capability.charset.c_str());
    cJSON_AddNumberToObject(font, "size", capability.size);
    cJSON_AddNumberToObject(font, "bpp", capability.bpp);
}

void Protocol::OnIncomingJson(std::function<void(const cJSON* root)> callback) {
    on_incoming_json_ = callback;
}

void Protocol::OnIncomingAudio(
    std::function<void(std::unique_ptr<AudioStreamPacket> packet)> callback) {
    on_incoming_audio_ = callback;
}

void Protocol::OnAudioChannelOpened(std::function<void()> callback) {
    on_audio_channel_opened_ = callback;
}

void Protocol::OnAudioChannelClosed(std::function<void()> callback) {
    on_audio_channel_closed_ = callback;
}

void Protocol::OnNetworkError(std::function<void(const std::string& message)> callback) {
    on_network_error_ = callback;
}

void Protocol::OnConnected(std::function<void()> callback) { on_connected_ = callback; }

void Protocol::OnDisconnected(std::function<void()> callback) { on_disconnected_ = callback; }

void Protocol::SetError(const std::string& message) {
    error_occurred_ = true;
    if (on_network_error_ != nullptr) {
        on_network_error_(message);
    }
}

void Protocol::SetError(const std::string& message, const std::string& detail) {
    if (detail.empty()) {
        SetError(message);
        return;
    }
    SetError(message + "\n" + detail);
}

void Protocol::SendAbortSpeaking(AbortReason reason) {
    std::string message = "{\"session_id\":\"" + session_id_ + "\",\"type\":\"abort\"";
    if (reason == kAbortReasonWakeWordDetected) {
        message += ",\"reason\":\"wake_word_detected\"";
    }
    message += "}";
    SendText(message);
}

void Protocol::SendWakeWordDetected(const std::string& wake_word) {
    std::string json = "{\"session_id\":\"" + session_id_ +
                       "\",\"type\":\"listen\",\"state\":\"detect\",\"text\":\"" + wake_word +
                       "\"}";
    SendText(json);
}

void Protocol::SendStartListening(ListeningMode mode) {
    std::string message = "{\"session_id\":\"" + session_id_ + "\"";
    message += ",\"type\":\"listen\",\"state\":\"start\"";
    if (mode == kListeningModeRealtime) {
        message += ",\"mode\":\"realtime\"";
    } else if (mode == kListeningModeAutoStop) {
        message += ",\"mode\":\"auto\"";
    } else {
        message += ",\"mode\":\"manual\"";
    }
    message += "}";
    SendText(message);
}

void Protocol::SendStopListening() {
    std::string message =
        "{\"session_id\":\"" + session_id_ + "\",\"type\":\"listen\",\"state\":\"stop\"}";
    SendText(message);
}

void Protocol::SendMcpMessage(const std::string& payload) {
    static constexpr const char kPrefix[] = "{\"session_id\":\"";
    static constexpr const char kMid[] = "\",\"type\":\"mcp\",\"payload\":";
    static constexpr const char kSuffix[] = "}";
    std::string message;
    message.reserve(sizeof(kPrefix) - 1 + session_id_.size() + sizeof(kMid) - 1 +
                    payload.size() + sizeof(kSuffix) - 1);
    message.append(kPrefix, sizeof(kPrefix) - 1);
    message.append(session_id_);
    message.append(kMid, sizeof(kMid) - 1);
    message.append(payload);
    message.append(kSuffix, sizeof(kSuffix) - 1);
    SendText(message);
}

void Protocol::SendUiSelect(const std::string& id, int index, const std::string& action) {
    cJSON* root = cJSON_CreateObject();
    if (root == nullptr) {
        return;
    }
    cJSON_AddStringToObject(root, "session_id", session_id_.c_str());
    cJSON_AddStringToObject(root, "type", "ui_select");
    cJSON_AddStringToObject(root, "id", id.c_str());
    cJSON_AddNumberToObject(root, "index", index);
    cJSON_AddStringToObject(root, "action", action.c_str());
    char* printed = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (printed != nullptr) {
        SendText(printed);
        cJSON_free(printed);
    }
}

bool Protocol::IsTimeout() const {
    const int kTimeoutSeconds = 120;
    auto now = std::chrono::steady_clock::now();
    auto duration = std::chrono::duration_cast<std::chrono::seconds>(now - last_incoming_time_);
    bool timeout = duration.count() > kTimeoutSeconds;
    if (timeout) {
        ESP_LOGE(TAG, "Channel timeout %ld seconds", (long)duration.count());
    }
    return timeout;
}

std::string Protocol::ExtractHelloLanguage(const std::string& hello_json) {
    if (hello_json.empty()) {
        return "";
    }
    cJSON* root = cJSON_ParseWithLength(hello_json.data(), hello_json.size());
    if (root == nullptr) {
        return "";
    }
    std::string result;
    const cJSON* language = cJSON_GetObjectItemCaseSensitive(root, "language");
    if (cJSON_IsString(language) && language->valuestring != nullptr) {
        result = language->valuestring;
    }
    cJSON_Delete(root);
    return result;
}

bool Protocol::ShouldCloseForLanguageChange(const std::string& session_language,
                                            const std::string& board_language,
                                            const std::string& target_language) {
    const std::string& effective_target = board_language.empty() ? target_language : board_language;
    return session_language != effective_target;
}

std::string Protocol::hello_language() const {
    std::lock_guard<std::mutex> lock(hello_language_mutex_);
    return hello_language_;
}

void Protocol::SetHelloLanguage(const std::string& language) {
    std::lock_guard<std::mutex> lock(hello_language_mutex_);
    hello_language_ = language;
}

void Protocol::ClearHelloLanguage() {
    std::lock_guard<std::mutex> lock(hello_language_mutex_);
    hello_language_.clear();
}
