import Cocoa
import FlutterMacOS

class MainFlutterWindow: NSWindow, NSDraggingDestination {
  private var desktopChannel: FlutterMethodChannel?
  private var statusItem: NSStatusItem?

  override func awakeFromNib() {
    let flutterViewController = FlutterViewController()
    let windowFrame = self.frame
    self.contentViewController = flutterViewController
    self.setFrame(windowFrame, display: true)
    self.title = "OmniDown"

    RegisterGeneratedPlugins(registry: flutterViewController)

    let channel = FlutterMethodChannel(
      name: "com.omnidown.app/desktop",
      binaryMessenger: flutterViewController.engine.binaryMessenger
    )
    self.desktopChannel = channel

    channel.setMethodCallHandler { [weak self] call, result in
      guard let self = self else {
        result(nil)
        return
      }
      switch call.method {
      case "setAlwaysOnTop":
        let enabled = (call.arguments as? Bool) ?? false
        self.level = enabled ? .floating : .normal
        result(true)
      case "setCompactMode":
        let compact = (call.arguments as? Bool) ?? false
        var frame = self.frame
        let targetSize = compact ? NSSize(width: 460, height: 560) : NSSize(width: 980, height: 720)
        frame.origin.y += (frame.size.height - targetSize.height)
        frame.size = targetSize
        self.setFrame(frame, display: true, animate: true)
        result(true)
      default:
        result(FlutterMethodNotImplemented)
      }
    }

    // Enable Downie-style URL & text drag-and-drop onto the macOS window
    self.registerForDraggedTypes([.URL, .string])
    self.setupMenuBarStatusItem()

    super.awakeFromNib()
  }

  private func setupMenuBarStatusItem() {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    if let button = item.button {
      button.title = "↓ OmniDown"
    }
    let menu = NSMenu()
    let showItem = NSMenuItem(title: "显示 OmniDown 主窗口", action: #selector(showMainWindow), keyEquivalent: "o")
    showItem.target = self
    menu.addItem(showItem)

    let pasteItem = NSMenuItem(title: "从剪贴板立即解析", action: #selector(parseFromClipboardMenu), keyEquivalent: "v")
    pasteItem.target = self
    menu.addItem(pasteItem)

    let hideItem = NSMenuItem(title: "隐藏窗口（仅留菜单栏）", action: #selector(hideMainWindow), keyEquivalent: "h")
    hideItem.target = self
    menu.addItem(hideItem)

    menu.addItem(NSMenuItem.separator())
    let quitItem = NSMenuItem(title: "退出 OmniDown", action: #selector(quitApp), keyEquivalent: "q")
    quitItem.target = self
    menu.addItem(quitItem)

    item.menu = menu
    self.statusItem = item
  }

  @objc private func showMainWindow() {
    self.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
  }

  @objc private func hideMainWindow() {
    self.orderOut(nil)
  }

  @objc private func parseFromClipboardMenu() {
    self.showMainWindow()
    self.desktopChannel?.invokeMethod("onMenuPasteExtract", arguments: nil)
  }

  @objc private func quitApp() {
    NSApp.terminate(nil)
  }

  @objc func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
    return .copy
  }

  @objc func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
    let pb = sender.draggingPasteboard
    if let urlStr = pb.string(forType: .URL), !urlStr.isEmpty {
      self.desktopChannel?.invokeMethod("onDroppedText", arguments: urlStr)
      return true
    }
    if let str = pb.string(forType: .string), !str.isEmpty {
      self.desktopChannel?.invokeMethod("onDroppedText", arguments: str)
      return true
    }
    return false
  }
}
