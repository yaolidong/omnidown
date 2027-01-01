import Foundation
import Security
import Testing
@testable import omnidown_client

struct RunnerTests {
  private final class Store {
    var data: Data? = Data("old".utf8)
    var readError: OSStatus?
    var updateStatus: OSStatus = errSecSuccess
    var addStatus: OSStatus = errSecSuccess
    var writes: [String] = []

    var vault: KeychainVault {
      KeychainVault(service: "test", copyMatching: { query, result in
        if let error = self.readError { return error }
        guard let data = self.data else { return errSecItemNotFound }
        result?.pointee = data as CFData
        return errSecSuccess
      }, update: { query, changes in
        self.writes.append("update")
        let attributes = changes as NSDictionary
        #expect(attributes.count == 1)
        if self.updateStatus == errSecSuccess {
          self.data = attributes[kSecValueData] as? Data
        }
        return self.updateStatus
      }, add: { item, _ in
        self.writes.append("add")
        if self.addStatus == errSecSuccess {
          self.data = (item as NSDictionary)[kSecValueData] as? Data
        }
        return self.addStatus
      })
    }
  }

  @Test func updatesExistingRecordInPlace() {
    let store = Store()
    #expect(store.vault.keychainWrite(account: "sites", value: "新") == errSecSuccess)
    #expect(store.writes == ["update"])
    #expect(store.data == Data("新".utf8))
  }

  @Test(arguments: [errSecAuthFailed, errSecInteractionNotAllowed, errSecMissingEntitlement])
  func failedUpdatePreservesRecord(status: OSStatus) {
    let store = Store()
    store.updateStatus = status
    store.addStatus = status
    #expect(store.vault.keychainWrite(account: "sites", value: "new") == status)
    #expect(store.writes == ["update"])
    #expect(store.data == Data("old".utf8))
  }

  @Test func unreadableRecordBlocksWrite() {
    let store = Store()
    store.readError = errSecAuthFailed
    #expect(store.vault.keychainWrite(account: "sites", value: "new") == errSecAuthFailed)
    #expect(store.writes.isEmpty)
    #expect(store.data == Data("old".utf8))
  }

  @Test func invalidUTF8IsNotMissing() {
    let store = Store()
    store.data = Data([0xff])
    #expect(store.vault.keychainRead(account: "sites").errorStatus == errSecDecode)
    #expect(store.vault.keychainWrite(account: "sites", value: "new") == errSecDecode)
    #expect(store.writes.isEmpty)
    #expect(store.data == Data([0xff]))
  }

  @Test(arguments: [errSecSuccess, errSecDuplicateItem, errSecAuthFailed])
  func missingRecordAllowsOneAdd(status: OSStatus) {
    let store = Store()
    store.data = nil
    store.updateStatus = errSecItemNotFound
    store.addStatus = status
    #expect(store.vault.keychainWrite(account: "sites", value: "new") == status)
    #expect(store.writes == ["add"])
    #expect(store.data == (status == errSecSuccess ? Data("new".utf8) : nil))
  }

  @Test func recordDisappearedBeforeUpdate() {
    let store = Store()
    store.updateStatus = errSecItemNotFound
    store.addStatus = errSecDuplicateItem
    #expect(store.vault.keychainWrite(account: "sites", value: "new") == errSecDuplicateItem)
    #expect(store.writes == ["update", "add"])
    #expect(store.data == Data("old".utf8))
  }
}
