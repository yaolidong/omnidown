import Cocoa
import FlutterMacOS
import Security

class MainFlutterWindow: NSWindow, NSDraggingDestination {
  private static weak var sharedDesktopChannel: FlutterMethodChannel?
  private var desktopChannel: FlutterMethodChannel?
  private var vaultChannel: FlutterMethodChannel?
  private var statusItem: NSStatusItem?
  private let keychain = KeychainVault(
    service: "com.omnidown.omnidownClient.vault",
    copyMatching: SecItemCopyMatching, update: SecItemUpdate, add: SecItemAdd
  )

  static func notifyWillTerminate() {
    sharedDesktopChannel?.invokeMethod("onAppWillTerminate", arguments: nil)
  }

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
    MainFlutterWindow.sharedDesktopChannel = channel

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
      case "pickDirectory":
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = "选择"
        panel.title = "选择 OmniDown 默认保存目录"
        if let initial = call.arguments as? String, !initial.isEmpty {
          panel.directoryURL = URL(fileURLWithPath: initial, isDirectory: true)
        }
        panel.beginSheetModal(for: self) { response in
          if response == .OK, let url = panel.url {
            result(url.path)
          } else {
            result(nil)
          }
        }
      default:
        result(FlutterMethodNotImplemented)
      }
    }

    // OS Keychain-backed encrypted credential vault (no plaintext SharedPreferences).
    let vault = FlutterMethodChannel(
      name: "com.omnidown.app/vault",
      binaryMessenger: flutterViewController.engine.binaryMessenger
    )
    self.vaultChannel = vault
    vault.setMethodCallHandler { [weak self] call, result in
      guard let self = self else {
        result(nil)
        return
      }
      let args = call.arguments as? [String: Any]
      switch call.method {
      case "read":
        guard let key = args?["key"] as? String, !key.isEmpty else {
          result(nil)
          return
        }
        let readRes = self.keychain.keychainRead(account: key)
        if let errStatus = readRes.errorStatus {
          result(FlutterError(
            code: "keychain_read_failed",
            message: "Keychain read failed (OSStatus \(errStatus))",
            details: Int(errStatus)
          ))
        } else {
          result(readRes.value)
        }
      case "write":
        guard let key = args?["key"] as? String, !key.isEmpty,
              let value = args?["value"] as? String else {
          result(false)
          return
        }
        let status = self.keychain.keychainWrite(account: key, value: value)
        if status == errSecSuccess {
          result(true)
        } else {
          result(FlutterError(
            code: "keychain_write_failed",
            message: "Keychain write failed (OSStatus \(status))",
            details: Int(status)
          ))
        }
      case "delete":
        guard let key = args?["key"] as? String, !key.isEmpty else {
          result(false)
          return
        }
        result(self.keychainDelete(account: key))
      case "deleteAll":
        result(self.keychainDeleteAll())
      default:
        result(FlutterMethodNotImplemented)
      }
    }

    // Enable Downie-style URL, text, and .webloc/.url/.txt file drag-and-drop onto the macOS window
    self.registerForDraggedTypes([.URL, .string, .fileURL])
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

  private func readBoundedFileData(_ fileUrl: URL, maxBytes: Int) -> Data? {
    guard (try? fileUrl.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true else {
      return nil
    }
    guard let handle = try? FileHandle(forReadingFrom: fileUrl) else { return nil }
    defer { try? handle.close() }
    return try? handle.read(upToCount: maxBytes)
  }

  private func extractUrlFromDroppedFile(_ fileUrl: URL) -> String? {
    let ext = fileUrl.pathExtension.lowercased()
    if ext == "webloc" {
      if let data = readBoundedFileData(fileUrl, maxBytes: 65536),
         let plist = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any],
         let raw = plist["URL"] as? String, !raw.isEmpty {
        return raw
      }
    } else if ext == "url" || ext == "txt" {
      if let data = readBoundedFileData(fileUrl, maxBytes: 8192),
         let content = String(data: data, encoding: .utf8) {
        if ext == "url" {
          for line in content.components(separatedBy: .newlines) {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.lowercased().hasPrefix("url=") {
              return String(trimmed.dropFirst(4))
            }
          }
        } else {
          let trimmed = content.trimmingCharacters(in: .whitespacesAndNewlines)
          if !trimmed.isEmpty { return String(trimmed.prefix(4096)) }
        }
      }
    }
    return nil
  }

  @objc func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
    let pb = sender.draggingPasteboard
    if let fileUrls = pb.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL],
       !fileUrls.isEmpty {
      let extracted = fileUrls.compactMap { extractUrlFromDroppedFile($0) }
      if !extracted.isEmpty {
        self.desktopChannel?.invokeMethod("onDroppedText", arguments: extracted.joined(separator: "\n"))
        return true
      }
      // Do not fall through to pasteboard `.string` with raw local file paths for unsupported files.
      return false
    }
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

  private func keychainDelete(account: String) -> Bool {
    let query: [String: Any] = [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: keychain.service,
      kSecAttrAccount as String: account,
    ]
    let status = SecItemDelete(query as CFDictionary)
    return status == errSecSuccess || status == errSecItemNotFound
  }

  private func keychainDeleteAll() -> Bool {
    let query: [String: Any] = [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: keychain.service,
    ]
    let status = SecItemDelete(query as CFDictionary)
    return status == errSecSuccess || status == errSecItemNotFound
  }
}

struct KeychainVault {
  let service: String
  let copyMatching: (CFDictionary, UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus
  let update: (CFDictionary, CFDictionary) -> OSStatus
  let add: (CFDictionary, UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus

  private func query(account: String) -> [String: Any] {
    [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: service,
      kSecAttrAccount as String: account,
    ]
  }

  func keychainRead(account: String) -> (value: String?, errorStatus: OSStatus?) {
    var request = query(account: account)
    request[kSecReturnData as String] = true
    request[kSecMatchLimit as String] = kSecMatchLimitOne
    var item: CFTypeRef?
    let status = copyMatching(request as CFDictionary, &item)
    if status == errSecItemNotFound { return (nil, nil) }
    guard status == errSecSuccess else { return (nil, status) }
    guard let data = item as? Data, let value = String(data: data, encoding: .utf8) else {
      return (nil, errSecDecode)
    }
    return (value, nil)
  }

  func keychainWrite(account: String, value: String) -> OSStatus {
    // Validate the stored bytes even when the caller skipped a read.
    let existing = keychainRead(account: account)
    if let error = existing.errorStatus { return error }

    var item = query(account: account)
    let data = Data(value.utf8)
    if existing.value != nil {
      let changes = [kSecValueData as String: data]
      let status = update(item as CFDictionary, changes as CFDictionary)
      // Preserve the original ACL on signing changes (errSecAuthFailed).
      guard status == errSecItemNotFound else { return status }
    }
    item[kSecValueData as String] = data
    return add(item as CFDictionary, nil)
  }
}
