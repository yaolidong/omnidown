#include "flutter_window.h"

#include <wincrypt.h>
#include <shlobj.h>
#include <flutter/standard_method_codec.h>
#include <filesystem>
#include <fstream>
#include <optional>
#include <string>
#include <vector>

#include "flutter/generated_plugin_registrant.h"

namespace {

bool IsSafeVaultKey(const std::string& key) {
  if (key.empty() || key.size() > 80) return false;
  for (char c : key) {
    if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
          (c >= '0' && c <= '9') || c == '.' || c == '_' || c == '-')) {
      return false;
    }
  }
  return true;
}

std::filesystem::path GetVaultDir() {
  PWSTR local_app_data = nullptr;
  std::filesystem::path base;
  if (SUCCEEDED(SHGetKnownFolderPath(FOLDERID_LocalAppData, 0, nullptr,
                                     &local_app_data)) &&
      local_app_data != nullptr) {
    base = std::filesystem::path(local_app_data) / L"OmniDown" / L"vault";
    CoTaskMemFree(local_app_data);
  } else {
    base = std::filesystem::temp_directory_path() / L"OmniDownVault";
  }
  std::error_code ec;
  std::filesystem::create_directories(base, ec);
  return base;
}

std::optional<std::string> DpapiRead(const std::string& key) {
  if (!IsSafeVaultKey(key)) return std::nullopt;
  auto path = GetVaultDir() / (key + ".bin");
  std::ifstream ifs(path, std::ios::binary);
  if (!ifs) return std::nullopt;
  std::vector<BYTE> cipher((std::istreambuf_iterator<char>(ifs)),
                           std::istreambuf_iterator<char>());
  if (cipher.empty()) return std::nullopt;
  DATA_BLOB in_blob{static_cast<DWORD>(cipher.size()), cipher.data()};
  DATA_BLOB out_blob{0, nullptr};
  if (!CryptUnprotectData(&in_blob, nullptr, nullptr, nullptr, nullptr,
                          CRYPTPROTECT_UI_FORBIDDEN, &out_blob)) {
    return std::nullopt;
  }
  std::string plain(reinterpret_cast<const char*>(out_blob.pbData),
                    out_blob.cbData);
  LocalFree(out_blob.pbData);
  return plain;
}

bool DpapiWrite(const std::string& key, const std::string& value) {
  if (!IsSafeVaultKey(key)) return false;
  DATA_BLOB in_blob{
      static_cast<DWORD>(value.size()),
      reinterpret_cast<BYTE*>(const_cast<char*>(value.data()))};
  DATA_BLOB out_blob{0, nullptr};
  if (!CryptProtectData(&in_blob, L"OmniDownVault", nullptr, nullptr, nullptr,
                        CRYPTPROTECT_UI_FORBIDDEN, &out_blob)) {
    return false;
  }
  auto dir = GetVaultDir();
  auto tmp = dir / (key + ".tmp");
  auto target = dir / (key + ".bin");
  bool ok = false;
  {
    std::ofstream ofs(tmp, std::ios::binary | std::ios::trunc);
    if (ofs) {
      ofs.write(reinterpret_cast<const char*>(out_blob.pbData), out_blob.cbData);
      ok = ofs.good();
    }
  }
  LocalFree(out_blob.pbData);
  if (ok) {
    std::error_code ec;
    std::filesystem::rename(tmp, target, ec);
    if (ec) {
      std::filesystem::copy_file(
          tmp, target, std::filesystem::copy_options::overwrite_existing, ec);
      ok = !ec;
      std::filesystem::remove(tmp, ec);
    }
  }
  return ok;
}

bool DpapiDelete(const std::string& key) {
  if (!IsSafeVaultKey(key)) return false;
  std::error_code ec;
  std::filesystem::remove(GetVaultDir() / (key + ".bin"), ec);
  return true;
}

bool DpapiDeleteAll() {
  std::error_code ec;
  auto dir = GetVaultDir();
  for (const auto& entry : std::filesystem::directory_iterator(dir, ec)) {
    if (entry.is_regular_file()) {
      std::filesystem::remove(entry.path(), ec);
    }
  }
  return true;
}

}  // namespace

FlutterWindow::FlutterWindow(const flutter::DartProject& project)
    : project_(project) {}

FlutterWindow::~FlutterWindow() {}

bool FlutterWindow::OnCreate() {
  if (!Win32Window::OnCreate()) {
    return false;
  }

  RECT frame = GetClientArea();

  flutter_controller_ = std::make_unique<flutter::FlutterViewController>(
      frame.right - frame.left, frame.bottom - frame.top, project_);
  if (!flutter_controller_->engine() || !flutter_controller_->view()) {
    return false;
  }
  RegisterPlugins(flutter_controller_->engine());
  SetChildContent(flutter_controller_->view()->GetNativeWindow());

  desktop_channel_ =
      std::make_unique<flutter::MethodChannel<flutter::EncodableValue>>(
          flutter_controller_->engine()->messenger(),
          "com.omnidown.app/desktop",
          &flutter::StandardMethodCodec::GetInstance());

  desktop_channel_->SetMethodCallHandler(
      [this](const flutter::MethodCall<flutter::EncodableValue>& call,
             std::unique_ptr<flutter::MethodResult<flutter::EncodableValue>>
                 result) {
        HWND hwnd = this->GetHandle();
        if (call.method_name() == "setAlwaysOnTop") {
          bool enabled = false;
          if (const auto* b = std::get_if<bool>(call.arguments())) {
            enabled = *b;
          }
          if (hwnd) {
            SetWindowPos(hwnd, enabled ? HWND_TOPMOST : HWND_NOTOPMOST, 0, 0, 0,
                         0, SWP_NOMOVE | SWP_NOSIZE);
          }
          result->Success(flutter::EncodableValue(true));
        } else if (call.method_name() == "setCompactMode") {
          bool compact = false;
          if (const auto* b = std::get_if<bool>(call.arguments())) {
            compact = *b;
          }
          if (hwnd) {
            SetWindowPos(hwnd, nullptr, 0, 0, compact ? 480 : 1024,
                         compact ? 580 : 740, SWP_NOMOVE | SWP_NOZORDER);
          }
          result->Success(flutter::EncodableValue(true));
        } else {
          result->NotImplemented();
        }
      });

  vault_channel_ =
      std::make_unique<flutter::MethodChannel<flutter::EncodableValue>>(
          flutter_controller_->engine()->messenger(),
          "com.omnidown.app/vault",
          &flutter::StandardMethodCodec::GetInstance());
  vault_channel_->SetMethodCallHandler(
      [](const flutter::MethodCall<flutter::EncodableValue>& call,
         std::unique_ptr<flutter::MethodResult<flutter::EncodableValue>>
             result) {
        const auto* args =
            std::get_if<flutter::EncodableMap>(call.arguments());
        auto get_str = [&](const char* k) -> std::string {
          if (!args) return "";
          auto it = args->find(flutter::EncodableValue(k));
          if (it == args->end()) return "";
          if (const auto* s = std::get_if<std::string>(&it->second)) return *s;
          return "";
        };
        if (call.method_name() == "read") {
          auto val = DpapiRead(get_str("key"));
          if (val.has_value()) {
            result->Success(flutter::EncodableValue(*val));
          } else {
            result->Success();
          }
        } else if (call.method_name() == "write") {
          result->Success(
              flutter::EncodableValue(DpapiWrite(get_str("key"), get_str("value"))));
        } else if (call.method_name() == "delete") {
          result->Success(flutter::EncodableValue(DpapiDelete(get_str("key"))));
        } else if (call.method_name() == "deleteAll") {
          result->Success(flutter::EncodableValue(DpapiDeleteAll()));
        } else {
          result->NotImplemented();
        }
      });

  flutter_controller_->engine()->SetNextFrameCallback([&]() {
    this->Show();
  });

  flutter_controller_->ForceRedraw();

  return true;
}

void FlutterWindow::OnDestroy() {
  vault_channel_ = nullptr;
  desktop_channel_ = nullptr;
  if (flutter_controller_) {
    flutter_controller_ = nullptr;
  }

  Win32Window::OnDestroy();
}

LRESULT
FlutterWindow::MessageHandler(HWND hwnd, UINT const message,
                              WPARAM const wparam,
                              LPARAM const lparam) noexcept {
  if (flutter_controller_) {
    std::optional<LRESULT> result =
        flutter_controller_->HandleTopLevelWindowProc(hwnd, message, wparam,
                                                      lparam);
    if (result) {
      return *result;
    }
  }

  switch (message) {
    case WM_FONTCHANGE:
      flutter_controller_->engine()->ReloadSystemFonts();
      break;
  }

  return Win32Window::MessageHandler(hwnd, message, wparam, lparam);
}
