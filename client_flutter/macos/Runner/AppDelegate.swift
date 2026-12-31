import Cocoa
import FlutterMacOS

@main
class AppDelegate: FlutterAppDelegate {
  override func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
    // Keep OmniDown alive in the macOS menu bar when window is closed (Downie menu-bar mode)
    return false
  }

  override func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
    if !flag {
      for window in sender.windows {
        window.makeKeyAndOrderFront(self)
      }
    }
    return true
  }

  override func applicationWillTerminate(_ notification: Notification) {
    // Best-effort notice to Flutter before process exit (graceful shutdown is
    // coordinated by AppLifecycleListener.onExitRequested on Flutter macOS).
    MainFlutterWindow.notifyWillTerminate()
    super.applicationWillTerminate(notification)
  }

  override func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool {
    return true
  }
}
