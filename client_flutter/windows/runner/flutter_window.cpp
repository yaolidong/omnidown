#include "flutter_window.h"

#include <wincrypt.h>
#include <shlobj.h>
#include <shobjidl.h>
#include <flutter/standard_method_codec.h>
#include <filesystem>
#include <fstream>
#include <optional>
#include <string>
#include <vector>

#include "flutter/generated_plugin_registrant.h"
#include "resource.h"

namespace {

constexpr UINT kTrayCallbackMsg = WM_APP + 101;
constexpr UINT kTrayIconId = 1001;
constexpr UINT kMenuShow = 2001;
constexpr UINT kMenuPaste = 2002;
constexpr UINT kMenuHide = 2003;
constexpr UINT kMenuQuit = 2004;

std::string WideToUtf8(const std::wstring& wide) {
  if (wide.empty()) return "";
  int needed = WideCharToMultiByte(
      CP_UTF8, 0, wide.c_str(), static_cast<int>(wide.size()), nullptr, 0,
      nullptr, nullptr);
  if (needed <= 0) return "";
  std::string out(static_cast<size_t>(needed), '\0');
  WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), static_cast<int>(wide.size()),
                      out.data(), needed, nullptr, nullptr);
  return out;
}

std::wstring Utf8ToWide(const std::string& utf8) {
  if (utf8.empty()) return L"";
  int needed = MultiByteToWideChar(
      CP_UTF8, 0, utf8.c_str(), static_cast<int>(utf8.size()), nullptr, 0);
  if (needed <= 0) return L"";
  std::wstring out(static_cast<size_t>(needed), L'\0');
  MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), static_cast<int>(utf8.size()),
                      out.data(), needed);
  return out;
}

std::optional<std::string> PickDirectoryDialog(HWND owner,
                                               const std::string& initial_dir) {
  IFileOpenDialog* dialog = nullptr;
  HRESULT hr = CoCreateInstance(CLSID_FileOpenDialog, nullptr,
                                CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&dialog));
  if (FAILED(hr) || dialog == nullptr) {
    return std::nullopt;
  }
  DWORD options = 0;
  if (SUCCEEDED(dialog->GetOptions(&options))) {
    dialog->SetOptions(options | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM);
  }
  dialog->SetTitle(L"选择 OmniDown 默认保存目录");
  if (!initial_dir.empty()) {
    std::wstring wide_dir = Utf8ToWide(initial_dir);
    IShellItem* initial_item = nullptr;
    if (!wide_dir.empty() &&
        SUCCEEDED(SHCreateItemFromParsingName(wide_dir.c_str(), nullptr,
                                              IID_PPV_ARGS(&initial_item))) &&
        initial_item != nullptr) {
      dialog->SetFolder(initial_item);
      initial_item->Release();
    }
  }

  std::optional<std::string> picked;
  if (SUCCEEDED(dialog->Show(owner))) {
    IShellItem* item = nullptr;
    if (SUCCEEDED(dialog->GetResult(&item)) && item != nullptr) {
      PWSTR path = nullptr;
      if (SUCCEEDED(item->GetDisplayName(SIGDN_FILESYSPATH, &path)) &&
          path != nullptr) {
        picked = WideToUtf8(std::wstring(path));
        CoTaskMemFree(path);
      }
      item->Release();
    }
  }
  dialog->Release();
  return picked;
}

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
  std::error_code ec;
  if (SUCCEEDED(SHGetKnownFolderPath(FOLDERID_LocalAppData, 0, nullptr,
                                     &local_app_data)) &&
      local_app_data != nullptr) {
    base = std::filesystem::path(local_app_data) / L"OmniDown" / L"vault";
    CoTaskMemFree(local_app_data);
  } else {
    base = std::filesystem::temp_directory_path(ec) / L"OmniDownVault";
  }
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
    if (entry.is_regular_file(ec)) {
      std::filesystem::remove(entry.path(), ec);
    }
  }
  return true;
}

std::string ExtractUrlFromDroppedFile(const std::wstring& path_str) {
  std::filesystem::path p(path_str);
  auto ext = p.extension().wstring();
  for (auto& ch : ext) {
    if (ch >= L'A' && ch <= L'Z') {
      ch = static_cast<wchar_t>(ch - L'A' + L'a');
    }
  }
  if (ext == L".url" || ext == L".txt") {
    std::ifstream ifs(p, std::ios::binary);
    if (ifs) {
      std::string line;
      std::string joined;
      while (std::getline(ifs, line) && joined.size() < 4096) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (ext == L".url") {
          if (line.rfind("URL=", 0) == 0 || line.rfind("url=", 0) == 0) {
            return line.substr(4);
          }
        } else if (!line.empty()) {
          if (!joined.empty()) joined.push_back('\n');
          joined += line;
        }
      }
      if (!joined.empty()) return joined;
    }
  }
  return "";
}

}  // namespace

FlutterWindow::FlutterWindow(const flutter::DartProject& project)
    : project_(project) {}

FlutterWindow::~FlutterWindow() { RemoveTrayIcon(); }

void FlutterWindow::SetupTrayIcon(HWND hwnd) {
  if (!hwnd || tray_installed_) return;
  ZeroMemory(&tray_data_, sizeof(tray_data_));
  tray_data_.cbSize = sizeof(NOTIFYICONDATAW);
  tray_data_.hWnd = hwnd;
  tray_data_.uID = kTrayIconId;
  tray_data_.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
  tray_data_.uCallbackMessage = kTrayCallbackMsg;
  tray_data_.hIcon = LoadIcon(GetModuleHandle(nullptr),
                              MAKEINTRESOURCE(IDI_APP_ICON));
  if (!tray_data_.hIcon) {
    tray_data_.hIcon = LoadIcon(nullptr, IDI_APPLICATION);
  }
  wcsncpy_s(tray_data_.szTip, L"OmniDown — 全平台媒体下载器", _TRUNCATE);
  tray_installed_ = Shell_NotifyIconW(NIM_ADD, &tray_data_) == TRUE;
}

void FlutterWindow::RemoveTrayIcon() {
  if (!tray_installed_) return;
  Shell_NotifyIconW(NIM_DELETE, &tray_data_);
  tray_installed_ = false;
}

void FlutterWindow::ShowTrayContextMenu(HWND hwnd) {
  HMENU menu = CreatePopupMenu();
  if (!menu) return;
  AppendMenuW(menu, MF_STRING, kMenuShow, L"显示 OmniDown 主窗口");
  AppendMenuW(menu, MF_STRING, kMenuPaste, L"从剪贴板立即解析");
  AppendMenuW(menu, MF_STRING, kMenuHide, L"隐藏窗口（保留系统托盘）");
  AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);
  AppendMenuW(menu, MF_STRING, kMenuQuit, L"退出 OmniDown");

  POINT pt{};
  GetCursorPos(&pt);
  SetForegroundWindow(hwnd);
  TrackPopupMenu(menu, TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, nullptr);
  PostMessage(hwnd, WM_NULL, 0, 0);
  DestroyMenu(menu);
}

void FlutterWindow::HandleDropFiles(HDROP hdrop) {
  if (!hdrop) return;
  if (!desktop_channel_) {
    DragFinish(hdrop);
    return;
  }
  UINT count = DragQueryFileW(hdrop, 0xFFFFFFFF, nullptr, 0);
  std::string collected;
  for (UINT i = 0; i < count; ++i) {
    UINT len = DragQueryFileW(hdrop, i, nullptr, 0);
    if (len == 0) continue;
    std::wstring buf(len + 1, L'\0');
    DragQueryFileW(hdrop, i, buf.data(), len + 1);
    buf.resize(len);
    std::string extracted = ExtractUrlFromDroppedFile(buf);
    if (!extracted.empty()) {
      if (!collected.empty()) collected.push_back('\n');
      collected += extracted;
    }
  }
  DragFinish(hdrop);
  if (!collected.empty()) {
    desktop_channel_->InvokeMethod(
        "onDroppedText",
        std::make_unique<flutter::EncodableValue>(collected));
  }
}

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

  HWND hwnd = this->GetHandle();
  if (hwnd) {
    DragAcceptFiles(hwnd, TRUE);
    SetupTrayIcon(hwnd);
  }

  desktop_channel_ =
      std::make_unique<flutter::MethodChannel<flutter::EncodableValue>>(
          flutter_controller_->engine()->messenger(),
          "com.omnidown.app/desktop",
          &flutter::StandardMethodCodec::GetInstance());

  desktop_channel_->SetMethodCallHandler(
      [this](const flutter::MethodCall<flutter::EncodableValue>& call,
             std::unique_ptr<flutter::MethodResult<flutter::EncodableValue>>
                 result) {
        HWND win = this->GetHandle();
        if (call.method_name() == "setAlwaysOnTop") {
          bool enabled = false;
          if (const auto* b = std::get_if<bool>(call.arguments())) {
            enabled = *b;
          }
          if (win) {
            SetWindowPos(win, enabled ? HWND_TOPMOST : HWND_NOTOPMOST, 0, 0, 0,
                         0, SWP_NOMOVE | SWP_NOSIZE);
          }
          result->Success(flutter::EncodableValue(true));
        } else if (call.method_name() == "setCompactMode") {
          bool compact = false;
          if (const auto* b = std::get_if<bool>(call.arguments())) {
            compact = *b;
          }
          if (win) {
            SetWindowPos(win, nullptr, 0, 0, compact ? 480 : 1024,
                         compact ? 580 : 740, SWP_NOMOVE | SWP_NOZORDER);
          }
          result->Success(flutter::EncodableValue(true));
        } else if (call.method_name() == "pickDirectory") {
          std::string initial_dir;
          if (call.arguments()) {
            if (const auto* s = std::get_if<std::string>(call.arguments())) {
              initial_dir = *s;
            }
          }
          auto chosen = PickDirectoryDialog(win, initial_dir);
          if (chosen.has_value()) {
            result->Success(flutter::EncodableValue(*chosen));
          } else {
            result->Success();
          }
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
  RemoveTrayIcon();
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
    case WM_DROPFILES:
      HandleDropFiles(reinterpret_cast<HDROP>(wparam));
      return 0;
    case kTrayCallbackMsg:
      if (lparam == WM_LBUTTONDBLCLK || lparam == WM_LBUTTONUP) {
        ShowWindow(hwnd, SW_RESTORE);
        SetForegroundWindow(hwnd);
      } else if (lparam == WM_RBUTTONUP) {
        ShowTrayContextMenu(hwnd);
      }
      return 0;
    case WM_COMMAND:
      switch (LOWORD(wparam)) {
        case kMenuShow:
          ShowWindow(hwnd, SW_RESTORE);
          SetForegroundWindow(hwnd);
          return 0;
        case kMenuPaste:
          ShowWindow(hwnd, SW_RESTORE);
          SetForegroundWindow(hwnd);
          if (desktop_channel_) {
            desktop_channel_->InvokeMethod("onMenuPasteExtract", nullptr);
          }
          return 0;
        case kMenuHide:
          ShowWindow(hwnd, SW_HIDE);
          return 0;
        case kMenuQuit:
          RemoveTrayIcon();
          DestroyWindow(hwnd);
          return 0;
        default:
          break;
      }
      break;
  }

  return Win32Window::MessageHandler(hwnd, message, wparam, lparam);
}
