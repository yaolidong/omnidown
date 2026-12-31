#include "flutter_window.h"

#include <wincrypt.h>
#include <shlobj.h>
#include <shobjidl.h>
#include <flutter/standard_method_codec.h>
#include <cwchar>
#include <filesystem>
#include <fstream>
#include <optional>
#include <sstream>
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

std::string ExtractUrlFromDroppedFile(const std::wstring& path_str) {
  std::filesystem::path p(path_str);
  std::error_code ec;
  if (!std::filesystem::is_regular_file(p, ec) || ec) {
    return "";
  }
  auto ext = p.extension().wstring();
  for (auto& ch : ext) {
    if (ch >= L'A' && ch <= L'Z') {
      ch = static_cast<wchar_t>(ch - L'A' + L'a');
    }
  }
  if (ext == L".url" || ext == L".txt") {
    std::ifstream ifs(p, std::ios::binary);
    if (ifs) {
      // Bounded read (8 KB) so huge single-line or binary files never stall the UI thread.
      constexpr size_t kMaxDropReadBytes = 8192;
      std::string raw(kMaxDropReadBytes, '\0');
      ifs.read(raw.data(), static_cast<std::streamsize>(raw.size()));
      raw.resize(static_cast<size_t>(ifs.gcount()));
      std::istringstream iss(raw);
      std::string line;
      std::string joined;
      while (std::getline(iss, line) && joined.size() < 4096) {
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
      if (!joined.empty()) return joined.substr(0, 4096);
    }
  }
  return "";
}

std::string CollectUrlsFromHdrop(HDROP hdrop) {
  if (!hdrop) return "";
  UINT count = DragQueryFileW(hdrop, 0xFFFFFFFF, nullptr, 0);
  if (count > 64) count = 64;
  std::string collected;
  for (UINT i = 0; i < count && collected.size() < 16384; ++i) {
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
  return collected;
}

// COM IDropTarget supporting browser address-bar URL drags (CF_UNICODETEXT /
// UniformResourceLocatorW) as well as Explorer .url/.txt file drops (CF_HDROP).
class UrlDropTarget final : public IDropTarget {
 public:
  explicit UrlDropTarget(FlutterWindow* owner)
      : ref_count_(1),
        owner_(owner),
        inet_url_w_fmt_(
            static_cast<CLIPFORMAT>(RegisterClipboardFormatW(L"UniformResourceLocatorW"))) {}

  void Detach() { owner_ = nullptr; }

  STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
    if (!ppv) return E_POINTER;
    if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IDropTarget)) {
      *ppv = static_cast<IDropTarget*>(this);
      AddRef();
      return S_OK;
    }
    *ppv = nullptr;
    return E_NOINTERFACE;
  }

  STDMETHODIMP_(ULONG) AddRef() override {
    return static_cast<ULONG>(InterlockedIncrement(&ref_count_));
  }

  STDMETHODIMP_(ULONG) Release() override {
    ULONG count = static_cast<ULONG>(InterlockedDecrement(&ref_count_));
    if (count == 0) {
      delete this;
    }
    return count;
  }

  STDMETHODIMP DragEnter(IDataObject* data_obj, DWORD key_state, POINTL pt,
                         DWORD* effect) override {
    if (!effect) return E_INVALIDARG;
    can_accept_ = SupportsData(data_obj);
    *effect = can_accept_ ? DROPEFFECT_COPY : DROPEFFECT_NONE;
    return S_OK;
  }

  STDMETHODIMP DragOver(DWORD key_state, POINTL pt, DWORD* effect) override {
    if (!effect) return E_INVALIDARG;
    *effect = can_accept_ ? DROPEFFECT_COPY : DROPEFFECT_NONE;
    return S_OK;
  }

  STDMETHODIMP DragLeave() override {
    can_accept_ = false;
    return S_OK;
  }

  STDMETHODIMP Drop(IDataObject* data_obj, DWORD key_state, POINTL pt,
                    DWORD* effect) override {
    if (!effect) return E_INVALIDARG;
    can_accept_ = false;
    if (!data_obj || !owner_) {
      *effect = DROPEFFECT_NONE;
      return S_OK;
    }
    std::string dropped = ExtractString(data_obj, inet_url_w_fmt_);
    bool had_hdrop = false;
    if (dropped.empty()) {
      FORMATETC fmt{CF_HDROP, nullptr, DVASPECT_CONTENT, -1, TYMED_HGLOBAL};
      STGMEDIUM stg{};
      if (SUCCEEDED(data_obj->GetData(&fmt, &stg))) {
        if (stg.tymed == TYMED_HGLOBAL && stg.hGlobal != nullptr) {
          had_hdrop = true;
          // DragQueryFileW expects the HGLOBAL handle itself cast to HDROP (not GlobalLock'd pointer).
          dropped = CollectUrlsFromHdrop(reinterpret_cast<HDROP>(stg.hGlobal));
        }
        ReleaseStgMedium(&stg);
      }
    }
    if (dropped.empty() && !had_hdrop) {
      dropped = ExtractString(data_obj, CF_UNICODETEXT);
    }
    if (!dropped.empty()) {
      owner_->OnOleDroppedText(dropped);
      *effect = DROPEFFECT_COPY;
    } else {
      *effect = DROPEFFECT_NONE;
    }
    return S_OK;
  }

 private:
  bool HasFormat(IDataObject* data_obj, CLIPFORMAT cf) const {
    if (!data_obj || cf == 0) return false;
    FORMATETC fmt{cf, nullptr, DVASPECT_CONTENT, -1, TYMED_HGLOBAL};
    return data_obj->QueryGetData(&fmt) == S_OK;
  }

  bool SupportsData(IDataObject* data_obj) const {
    return HasFormat(data_obj, inet_url_w_fmt_) ||
           HasFormat(data_obj, CF_UNICODETEXT) ||
           HasFormat(data_obj, CF_HDROP);
  }

  std::string ExtractString(IDataObject* data_obj, CLIPFORMAT cf) const {
    if (!data_obj || cf == 0) return "";
    FORMATETC fmt{cf, nullptr, DVASPECT_CONTENT, -1, TYMED_HGLOBAL};
    STGMEDIUM stg{};
    if (FAILED(data_obj->GetData(&fmt, &stg))) return "";
    std::string result;
    if (stg.tymed == TYMED_HGLOBAL && stg.hGlobal != nullptr) {
      const wchar_t* raw = static_cast<const wchar_t*>(GlobalLock(stg.hGlobal));
      if (raw != nullptr) {
        SIZE_T max_chars = GlobalSize(stg.hGlobal) / sizeof(wchar_t);
        size_t len = wcsnlen(raw, max_chars);
        if (len > 4096) len = 4096;
        result = WideToUtf8(std::wstring(raw, len));
        GlobalUnlock(stg.hGlobal);
      }
    }
    ReleaseStgMedium(&stg);
    return result;
  }

  volatile LONG ref_count_;
  FlutterWindow* owner_;
  CLIPFORMAT inet_url_w_fmt_;
  bool can_accept_ = false;
};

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

struct DpapiReadResult {
  bool found = false;
  bool error = false;
  std::string value;
};

DpapiReadResult DpapiRead(const std::string& key) {
  DpapiReadResult res;
  if (!IsSafeVaultKey(key)) return res;
  auto path = GetVaultDir() / (key + ".bin");
  std::error_code ec;
  const bool exists = std::filesystem::exists(path, ec);
  if (ec) {
    res.error = true;
    return res;
  }
  if (!exists) return res;
  std::ifstream ifs(path, std::ios::binary);
  if (!ifs) {
    res.found = true;
    res.error = true;
    return res;
  }
  std::vector<BYTE> cipher((std::istreambuf_iterator<char>(ifs)),
                           std::istreambuf_iterator<char>());
  if (cipher.empty()) {
    res.found = true;
    res.error = true;
    return res;
  }
  DATA_BLOB in_blob{static_cast<DWORD>(cipher.size()), cipher.data()};
  DATA_BLOB out_blob{0, nullptr};
  if (!CryptUnprotectData(&in_blob, nullptr, nullptr, nullptr, nullptr,
                          CRYPTPROTECT_UI_FORBIDDEN, &out_blob)) {
    res.found = true;
    res.error = true;
    return res;
  }
  res.found = true;
  res.value.assign(reinterpret_cast<const char*>(out_blob.pbData),
                   out_blob.cbData);
  SecureZeroMemory(out_blob.pbData, out_blob.cbData);
  LocalFree(out_blob.pbData);
  return res;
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
  auto tmp = dir / (key + "." + std::to_string(GetCurrentProcessId()) + "." +
                    std::to_string(GetTickCount64()) + ".tmp");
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
  std::error_code ec;
  if (ok) {
    std::filesystem::rename(tmp, target, ec);
    if (ec) {
      std::filesystem::copy_file(
          tmp, target, std::filesystem::copy_options::overwrite_existing, ec);
      ok = !ec;
      std::filesystem::remove(tmp, ec);
    }
  } else {
    std::filesystem::remove(tmp, ec);
  }
  return ok;
}

bool DpapiDelete(const std::string& key) {
  if (!IsSafeVaultKey(key)) return false;
  std::error_code ec;
  std::filesystem::remove(GetVaultDir() / (key + ".bin"), ec);
  return !ec;
}

bool DpapiDeleteAll() {
  std::error_code ec;
  auto dir = GetVaultDir();
  bool all_ok = true;
  for (const auto& entry : std::filesystem::directory_iterator(dir, ec)) {
    if (entry.is_regular_file(ec)) {
      std::error_code rm_ec;
      std::filesystem::remove(entry.path(), rm_ec);
      if (rm_ec) all_ok = false;
    }
  }
  return all_ok && !ec;
}

}  // namespace

FlutterWindow::FlutterWindow(const flutter::DartProject& project)
    : project_(project) {}

FlutterWindow::~FlutterWindow() { RemoveTrayIcon(); }

void FlutterWindow::OnOleDroppedText(const std::string& text) {
  if (desktop_channel_ && !text.empty()) {
    desktop_channel_->InvokeMethod(
        "onDroppedText",
        std::make_unique<flutter::EncodableValue>(text));
  }
}

void FlutterWindow::RestoreAndFocusWindow(HWND hwnd) {
  if (!hwnd) return;
  if (IsIconic(hwnd)) {
    ShowWindow(hwnd, SW_RESTORE);
  } else {
    ShowWindow(hwnd, SW_SHOW);
  }
  SetForegroundWindow(hwnd);
}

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
  std::string collected = CollectUrlsFromHdrop(hdrop);
  DragFinish(hdrop);
  if (desktop_channel_ && !collected.empty()) {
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
  HWND flutter_hwnd = flutter_controller_->view()->GetNativeWindow();
  SetChildContent(flutter_hwnd);

  taskbar_created_msg_ = RegisterWindowMessageW(L"TaskbarCreated");

  HWND hwnd = this->GetHandle();
  if (hwnd) {
    SetupTrayIcon(hwnd);
    auto* target = new UrlDropTarget(this);
    // Register OLE IDropTarget on the Flutter child surface so browser URL drags
    // work everywhere across the client area; fall back to top-level HWND.
    if (flutter_hwnd && SUCCEEDED(RegisterDragDrop(flutter_hwnd, target))) {
      drop_target_ = target;
      drop_hwnd_ = flutter_hwnd;
    } else if (SUCCEEDED(RegisterDragDrop(hwnd, target))) {
      drop_target_ = target;
      drop_hwnd_ = hwnd;
    } else {
      target->Release();
      DragAcceptFiles(hwnd, TRUE);
    }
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
            UINT dpi = GetDpiForWindow(win);
            if (dpi == 0) dpi = 96;
            int w = MulDiv(compact ? 480 : 1024, static_cast<int>(dpi), 96);
            int h = MulDiv(compact ? 580 : 740, static_cast<int>(dpi), 96);
            SetWindowPos(win, nullptr, 0, 0, w, h, SWP_NOMOVE | SWP_NOZORDER);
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
          auto res = DpapiRead(get_str("key"));
          if (res.error) {
            result->Error("dpapi_read_failed", "DPAPI vault read failed");
          } else if (res.found) {
            result->Success(flutter::EncodableValue(res.value));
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
  if (drop_hwnd_) {
    RevokeDragDrop(drop_hwnd_);
    drop_hwnd_ = nullptr;
  }
  if (drop_target_) {
    static_cast<UrlDropTarget*>(drop_target_)->Detach();
    drop_target_->Release();
    drop_target_ = nullptr;
  }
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
  // Intercept close-to-tray BEFORE Flutter's WindowsLifecycleManager sees WM_CLOSE,
  // otherwise HandleTopLevelWindowProc triggers Dart's onExitRequested and kills the sidecar.
  if (message == WM_CLOSE && !allow_quit_ && tray_installed_) {
    ShowWindow(hwnd, SW_HIDE);
    return 0;
  }

  if (flutter_controller_) {
    std::optional<LRESULT> result =
        flutter_controller_->HandleTopLevelWindowProc(hwnd, message, wparam,
                                                      lparam);
    if (result) {
      return *result;
    }
  }

  if (taskbar_created_msg_ != 0 && message == taskbar_created_msg_) {
    tray_installed_ = false;
    SetupTrayIcon(hwnd);
    return 0;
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
        RestoreAndFocusWindow(hwnd);
      } else if (lparam == WM_RBUTTONUP) {
        ShowTrayContextMenu(hwnd);
      }
      return 0;
    case WM_COMMAND:
      switch (LOWORD(wparam)) {
        case kMenuShow:
          RestoreAndFocusWindow(hwnd);
          return 0;
        case kMenuPaste:
          RestoreAndFocusWindow(hwnd);
          if (desktop_channel_) {
            desktop_channel_->InvokeMethod("onMenuPasteExtract", nullptr);
          }
          return 0;
        case kMenuHide:
          ShowWindow(hwnd, SW_HIDE);
          return 0;
        case kMenuQuit:
          // Route real quit through WM_CLOSE so Flutter's AppLifecycleListener.onExitRequested
          // runs graceful sidecar shutdown & history persistence before WM_DESTROY exits.
          allow_quit_ = true;
          RemoveTrayIcon();
          PostMessage(hwnd, WM_CLOSE, 0, 0);
          return 0;
        default:
          break;
      }
      break;
  }

  return Win32Window::MessageHandler(hwnd, message, wparam, lparam);
}
