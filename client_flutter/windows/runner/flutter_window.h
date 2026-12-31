#ifndef RUNNER_FLUTTER_WINDOW_H_
#define RUNNER_FLUTTER_WINDOW_H_

#include <flutter/dart_project.h>
#include <flutter/encodable_value.h>
#include <flutter/flutter_view_controller.h>
#include <flutter/method_channel.h>
#include <shellapi.h>

#include <memory>

#include "win32_window.h"

// A window that hosts a Flutter view and desktop window controls.
class FlutterWindow : public Win32Window {
 public:
  explicit FlutterWindow(const flutter::DartProject& project);
  virtual ~FlutterWindow();

 protected:
  bool OnCreate() override;
  void OnDestroy() override;
  LRESULT MessageHandler(HWND window, UINT const message, WPARAM const wparam,
                         LPARAM const lparam) noexcept override;

 private:
  void SetupTrayIcon(HWND hwnd);
  void RemoveTrayIcon();
  void ShowTrayContextMenu(HWND hwnd);
  void HandleDropFiles(HDROP hdrop);

  flutter::DartProject project_;
  std::unique_ptr<flutter::FlutterViewController> flutter_controller_;
  std::unique_ptr<flutter::MethodChannel<flutter::EncodableValue>> desktop_channel_;
  std::unique_ptr<flutter::MethodChannel<flutter::EncodableValue>> vault_channel_;
  NOTIFYICONDATAW tray_data_{};
  bool tray_installed_ = false;
};

#endif  // RUNNER_FLUTTER_WINDOW_H_
