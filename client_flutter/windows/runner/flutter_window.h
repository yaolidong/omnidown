#ifndef RUNNER_FLUTTER_WINDOW_H_
#define RUNNER_FLUTTER_WINDOW_H_

#include <flutter/dart_project.h>
#include <flutter/encodable_value.h>
#include <flutter/flutter_view_controller.h>
#include <flutter/method_channel.h>
#include <ole2.h>
#include <shellapi.h>

#include <memory>
#include <string>

#include "win32_window.h"

// A window that does nothing but host a Flutter view.
class FlutterWindow : public Win32Window {
 public:
  // Creates a new FlutterWindow hosting a Flutter view running |project|.
  explicit FlutterWindow(const flutter::DartProject& project);
  virtual ~FlutterWindow();

  void OnOleDroppedText(const std::string& text);

 protected:
  // Win32Window:
  bool OnCreate() override;
  void OnDestroy() override;
  LRESULT MessageHandler(HWND window, UINT const message, WPARAM const wparam,
                         LPARAM const lparam) noexcept override;

 private:
  void SetupTrayIcon(HWND hwnd);
  void RemoveTrayIcon();
  void ShowTrayContextMenu(HWND hwnd);
  void RestoreAndFocusWindow(HWND hwnd);
  void HandleDropFiles(HDROP hdrop);

  flutter::DartProject project_;
  std::unique_ptr<flutter::FlutterViewController> flutter_controller_;
  std::unique_ptr<flutter::MethodChannel<flutter::EncodableValue>> desktop_channel_;
  std::unique_ptr<flutter::MethodChannel<flutter::EncodableValue>> vault_channel_;
  NOTIFYICONDATAW tray_data_{};
  bool tray_installed_ = false;
  bool allow_quit_ = false;
  UINT taskbar_created_msg_ = 0;
  IDropTarget* drop_target_ = nullptr;
  HWND drop_hwnd_ = nullptr;
};

#endif  // RUNNER_FLUTTER_WINDOW_H_
