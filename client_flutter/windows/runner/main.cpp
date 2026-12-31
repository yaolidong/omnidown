#include <flutter/dart_project.h>
#include <flutter/flutter_view_controller.h>
#include <ole2.h>
#include <windows.h>

#include "flutter_window.h"
#include "utils.h"

int APIENTRY wWinMain(_In_ HINSTANCE instance, _In_opt_ HINSTANCE prev,
                      _In_ wchar_t *command_line, _In_ int show_command) {
  // Single-instance guard: bring existing OmniDown window to the front instead of
  // spawning a conflicting second instance on port 8080.
  HANDLE single_mutex =
      ::CreateMutexW(nullptr, TRUE, L"Local\\OmniDownSingleInstanceMutex");
  if (single_mutex != nullptr && ::GetLastError() == ERROR_ALREADY_EXISTS) {
    HWND existing = ::FindWindowW(L"FLUTTER_RUNNER_WIN32_WINDOW", L"OmniDown");
    if (existing != nullptr) {
      if (::IsIconic(existing)) {
        ::ShowWindow(existing, SW_RESTORE);
      } else {
        ::ShowWindow(existing, SW_SHOW);
      }
      ::SetForegroundWindow(existing);
    }
    ::CloseHandle(single_mutex);
    return EXIT_SUCCESS;
  }

  // Attach to console when present (e.g., 'flutter run') or create a
  // new console when running with a debugger.
  if (!::AttachConsole(ATTACH_PARENT_PROCESS) && ::IsDebuggerPresent()) {
    CreateAndAttachConsole();
  }

  // Initialize OLE (required for COM IDropTarget browser URL drag-and-drop and
  // IFileOpenDialog folder picker). Keep FlutterWindow inside an inner scope so
  // RevokeDragDrop/Release always run before OleUninitialize().
  const HRESULT ole_hr = ::OleInitialize(nullptr);
  int exit_code = EXIT_SUCCESS;
  {
    flutter::DartProject project(L"data");

    std::vector<std::string> command_line_arguments =
        GetCommandLineArguments();

    project.set_dart_entrypoint_arguments(std::move(command_line_arguments));

    FlutterWindow window(project);
    Win32Window::Point origin(10, 10);
    Win32Window::Size size(1280, 720);
    if (!window.Create(L"OmniDown", origin, size)) {
      exit_code = EXIT_FAILURE;
    } else {
      // Hiding to tray intercepts WM_CLOSE without destroying the window;
      // real quit destroys the window and triggers Win32Window's WM_DESTROY -> PostQuitMessage.
      window.SetQuitOnClose(true);

      ::MSG msg;
      while (::GetMessage(&msg, nullptr, 0, 0)) {
        ::TranslateMessage(&msg);
        ::DispatchMessage(&msg);
      }
    }
  }

  if (SUCCEEDED(ole_hr)) {
    ::OleUninitialize();
  }
  if (single_mutex != nullptr) {
    ::CloseHandle(single_mutex);
  }
  return exit_code;
}
