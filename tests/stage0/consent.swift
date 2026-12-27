// Test-only UI access. Target verified native controls, never coordinate clicks.
import AppKit
import ApplicationServices

func require(_ condition: Bool, _ message: String) {
  if !condition {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
  }
}

let args = CommandLine.arguments
require(args.count >= 2, "missing operation")
let op = args[1]
if op == "receipt" {
  guard args.count == 4, args[3].count == 12, let marker = UInt64(args[3], radix: 16),
    let data = try? Data(contentsOf: URL(fileURLWithPath: args[2])),
    let image = NSBitmapImageRep(data: data),
    image.pixelsWide >= 260, image.pixelsHigh >= 16
  else {
    require(false, "invalid receipt image or marker")
    exit(1)
  }
  let expected = (2 << 50) | (marker << 2) | 1
  for index in 0..<52 {
    let x = (2 * index + 1) * image.pixelsWide / 104
    guard let color = image.colorAt(x: x, y: 6)?.usingColorSpace(.genericGray) else { exit(1) }
    let black = (expected >> (51 - index)) & 1 == 1
    require(
      color.alphaComponent == 1
        && (black ? color.whiteComponent < 0.1 : color.whiteComponent > 0.9),
      "capture missing receipt marker")
  }
  exit(0)
}
let session = CGSessionCopyCurrentDictionary() as? [String: Any]
require(
  session?["CGSSessionScreenIsLocked"] as? Bool != true
    && session?["kCGSSessionOnConsoleKey"] as? Bool == true, "desktop locked or inactive")
require(AXIsProcessTrusted(), "Accessibility is unavailable to this runner")
if op == "check" { exit(0) }
require(args.count == 9, "expected PID, root, extension, guard, alias, origin and code")
let pid = pid_t(args[2]) ?? 0
let root = URL(fileURLWithPath: args[3])
let ext = args[4]
let marker = args[5]
let alias = args[6]
let origin = args[7]
let code = args[8]
require(
  pid > 1 && args[3] == "/private/tmp/" + root.lastPathComponent
    && root.lastPathComponent.hasPrefix("hctl-"), "unexpected target")
let lock = try FileManager.default.destinationOfSymbolicLink(
  atPath: root.appendingPathComponent("User Data/SingletonLock").path)
require(
  lock.hasSuffix("-\(pid)")
    && NSRunningApplication(processIdentifier: pid)?.bundleIdentifier == "net.imput.helium",
  "unexpected browser")
require(
  ["A", "B"].contains(alias) && marker.hasPrefix(alias) && marker.count == 17
    && origin.range(of: "^http://127[.]0[.]0[.]1:[0-9]{1,5}$", options: .regularExpression) != nil
    && ext.range(of: "^[a-p]{32}$", options: .regularExpression) != nil, "unexpected scope")
let app = AXUIElementCreateApplication(pid)
func attr(_ e: AXUIElement, _ key: String) -> AnyObject? {
  var result: CFTypeRef?
  AXUIElementCopyAttributeValue(e, key as CFString, &result)
  return result
}
func string(_ e: AXUIElement, _ key: String) -> String { attr(e, key) as? String ?? "" }
func role(_ e: AXUIElement) -> String { string(e, "AXRole") }
func label(_ e: AXUIElement) -> [String] {
  ["AXTitle", "AXDescription", "AXValue"].map { string(e, $0) }.filter { !$0.isEmpty }
}
func windows() -> [AXUIElement] { attr(app, "AXWindows") as? [AXUIElement] ?? [] }
func tree(_ element: AXUIElement, _ depth: Int = 0) -> [AXUIElement] {
  if depth > 28 || ["AXApplication", "AXMenuBar"].contains(role(element)) { return [] }
  if role(element) == "AXWebArea" { return [element] }
  return [element]
    + ((attr(element, "AXChildren") as? [AXUIElement]) ?? []).flatMap { tree($0, depth + 1) }
}
func press(_ e: AXUIElement) {
  var target: pid_t = 0
  AXUIElementGetPid(e, &target)
  require(
    target == pid && AXUIElementPerformAction(e, kAXPressAction as CFString) == .success,
    "AXPress failed")
}
func unique(_ elements: [AXUIElement], _ reason: String) -> AXUIElement {
  require(elements.count == 1, reason)
  return elements[0]
}
let win = unique(
  windows().filter {
    role($0) == "AXWindow" && string($0, "AXTitle").contains("heliumctl " + marker)
  }, "missing or ambiguous synthetic window")
if op == "minimize" || op == "restore" {
  let flag = op == "minimize" ? kCFBooleanTrue : kCFBooleanFalse
  require(
    AXUIElementSetAttributeValue(win, kAXMinimizedAttribute as CFString, flag!) == .success,
    "could not change test window state")
  exit(0)
}
func bounds() -> CGRect {
  var point = CGPoint.zero
  var size = CGSize.zero
  guard let position = attr(win, "AXPosition"), let extent = attr(win, "AXSize"),
    AXValueGetValue(position as! AXValue, .cgPoint, &point),
    AXValueGetValue(extent as! AXValue, .cgSize, &size),
    size.width > 0, size.height > 0
  else { exit(1) }
  return CGRect(origin: point, size: size)
}
if op == "cover" {
  let app = NSApplication.shared
  app.setActivationPolicy(.accessory)
  let rect = bounds()
  let frame = CGRect(
    x: rect.minX, y: NSScreen.screens[0].frame.height - rect.maxY,
    width: rect.width, height: rect.height)
  let cover = NSWindow(contentRect: frame, styleMask: .borderless, backing: .buffered, defer: false)
  cover.backgroundColor = .windowBackgroundColor
  let title = NSTextField(labelWithString: "heliumctl • Covered window test")
  title.frame.origin = CGPoint(x: 32, y: 32)
  cover.contentView?.addSubview(title)
  cover.orderFrontRegardless()
  // Never leave an overlay if the parent harness exits.
  FileHandle.standardInput.readabilityHandler = { _ in exit(0) }
  DispatchQueue.main.asyncAfter(deadline: .now() + 45) { exit(1) }
  app.run()
  exit(1)
}
if op == "focus" {
  if let cover = pid_t(code) {
    let rows =
      CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID) as? [[String: Any]] ?? []
    let target = bounds()
    let matching = rows.filter { row in
      guard let owner = row["kCGWindowOwnerPID"] as? pid_t, owner == pid || owner == cover,
        let rect = row["kCGWindowBounds"] as? [String: CGFloat],
        let frame = CGRect(dictionaryRepresentation: rect as CFDictionary)
      else { return false }
      return frame.contains(target) && row["kCGWindowAlpha"] as? Double == 1
    }
    let targets = matching.filter {
      $0["kCGWindowOwnerPID"] as? pid_t == pid
        && $0["kCGWindowName"] as? String == "heliumctl " + marker
    }
    require(
      matching.first?["kCGWindowOwnerPID"] as? pid_t == cover && targets.count == 1,
      "cannot confirm cover over the selected profile")
  }
  guard let front = NSWorkspace.shared.frontmostApplication?.processIdentifier,
    let main = attr(win, "AXMain") as? Bool, let minimized = attr(win, "AXMinimized") as? Bool
  else {
    require(false, "missing focus evidence")
    exit(1)
  }
  print(front, main, minimized)
  exit(0)
}
if op == "inspect" {
  for e in tree(win) where ["AXButton", "AXMenuButton", "AXPopUpButton"].contains(role(e)) {
    print(role(e), label(e))
  }
  exit(0)
}
func buttons(_ elements: [AXUIElement], _ title: String) -> [AXUIElement] {
  elements.filter {
    ["AXButton", "AXMenuButton", "AXPopUpButton"].contains(role($0)) && label($0).contains(title)
  }
}
let stopTitle = "Stop heliumctl test from debugging your browser"
if op == "warning" {
  // Absence requires a complete native read, including the Stop bubble outside
  // the toolbar. Never descend into a page or extension web area.
  var toolbarCount = 0
  var toolbarNames = Set<String>()
  var hasGuard = false
  var warning = false
  func inspectNative(_ e: AXUIElement, depth: Int = 0, inToolbar: Bool = false) {
    let kind = role(e)
    require(!kind.isEmpty && depth <= 28, "incomplete native inspection")
    if kind == "AXWebArea" {
      if (attr(e, "AXURL") as? URL)?.absoluteString == origin + "/" + marker + "/guard" {
        hasGuard = true
      }
      return
    }
    if kind == "AXToolbar" { toolbarCount += 1 }
    let toolbar = inToolbar || kind == "AXToolbar"
    if ["AXButton", "AXMenuButton", "AXPopUpButton"].contains(kind) {
      let names = label(e)
      let systemControl = [
        "AXCloseButton", "AXMinimizeButton", "AXZoomButton", "AXFullScreenButton",
      ]
      .contains(string(e, "AXSubrole"))
      require(!names.isEmpty || (!toolbar && systemControl), "unreadable native control")
      if toolbar { toolbarNames.formUnion(names) }
      if names.contains("Debugging started") || names.contains(stopTitle) { warning = true }
    }
    var count: CFIndex = 0
    require(
      AXUIElementGetAttributeValueCount(e, kAXChildrenAttribute as CFString, &count) == .success,
      "cannot count native children")
    if count == 0 { return }
    let children = attr(e, "AXChildren") as? [AXUIElement] ?? []
    require(children.count == count, "incomplete native children")
    for child in children { inspectNative(child, depth: depth + 1, inToolbar: toolbar) }
  }
  inspectNative(win)
  require(
    toolbarCount == 1 && hasGuard && toolbarNames.contains("Extensions")
      && toolbarNames.contains("Reload"), "cannot verify test toolbar")
  print(warning ? 1 : 0)
  exit(0)
}
let decision = ["stage-allow", "late-allow"].contains(op) ? "Allow" : op
require(["Allow", "Deny", "Stop", "native-stop", "reload"].contains(decision), "unknown request")
if op != "late-allow" {
  require(AXUIElementPerformAction(win, kAXRaiseAction as CFString) == .success, "raise failed")
  Thread.sleep(forTimeInterval: 0.25)
}
func key(_ key: CGKeyCode) {
  require(
    NSWorkspace.shared.frontmostApplication?.processIdentifier == pid
      && attr(win, "AXMain") as? Bool == true, "test window not focused")
  for down in [true, false] {
    CGEvent(keyboardEventSource: nil, virtualKey: key, keyDown: down)?.postToPid(pid)
  }
}

if op == "reload" {
  require(
    code.range(of: "^" + alias + "[0-9a-f]{16}$", options: .regularExpression) != nil,
    "invalid test run")
  func select(_ name: String, _ page: String) {
    let title = "heliumctl " + name
    press(
      unique(
        tree(win).filter { role($0) == "AXRadioButton" && label($0).contains(title) },
        "ambiguous test tab"))
    Thread.sleep(forTimeInterval: 0.3)
    require(
      string(win, "AXTitle").hasPrefix(title)
        && tree(win).contains {
          role($0) == "AXWebArea"
            && (attr($0, "AXURL") as? URL)?.absoluteString == origin + "/" + name + "/" + page
        }, "test tab mismatch")
  }
  select(code, "controls")
  press(unique(buttons(tree(win), "Reload"), "missing Reload"))
  Thread.sleep(forTimeInterval: 0.4)
  require(buttons(tree(win), "Reload").count == 1, "reload did not finish")
  select(marker, "guard")
  exit(0)
}
if op == "native-stop" {
  let title = stopTitle
  if buttons(tree(win), title).isEmpty {
    press(unique(buttons(tree(win), "Debugging started"), "no debugger warning"))
    Thread.sleep(forTimeInterval: 0.2)
  }
  press(unique(buttons(tree(win), title), "missing or ambiguous native Stop"))
  exit(0)
}
require(
  code.range(of: "^[0-9a-f]{8}$", options: .regularExpression) != nil, "unknown consent request")
if op != "late-allow" {
  let native = tree(win)
  let pinned = buttons(native, "heliumctl test")
  if pinned.isEmpty {
    press(unique(buttons(native, "Extensions"), "Extensions button unavailable"))
    Thread.sleep(forTimeInterval: 0.4)
    press(
      unique(buttons(tree(win), "heliumctl test"), "missing extension action"))
  } else {
    press(unique(pinned, "ambiguous extension action"))
  }
  Thread.sleep(forTimeInterval: 0.6)
}
func verifiedPopups() -> [AXUIElement] {
  tree(win).filter {
    role($0) == "AXWebArea"
      && (attr($0, "AXURL") as? URL)?.absoluteString == "chrome-extension://" + ext + "/popup.html"
  }
}
let popup = unique(verifiedPopups(), "missing verified approval popup")
let rows = (attr(popup, "AXChildren") as? [AXUIElement] ?? []).flatMap { tree($0) }
let codeElement = unique(
  rows.filter { role($0) == "AXStaticText" && label($0).contains(alias + " • " + code) },
  "approval code or alias mismatch")
var row = codeElement
for _ in 0..<6 {
  guard let parent = attr(row, "AXParent") else { break }
  row = parent as! AXUIElement
  if role(row) == "AXWebArea" { break }
  let nodes = tree(row)
  if nodes.contains(where: { label($0).contains(origin) }) && !buttons(nodes, decision).isEmpty {
    require(
      nodes.filter {
        role($0) == "AXStaticText" && label($0).contains(where: { $0.contains(" • ") })
      }.count == 1, "ambiguous scope")
    let button = unique(buttons(nodes, decision), "ambiguous decision")
    require(
      AXUIElementSetAttributeValue(button, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        == .success, "focus failed")
    Thread.sleep(forTimeInterval: 0.12)
    require(
      verifiedPopups() == [popup] && attr(button, "AXFocused") as? Bool == true,
      "button not focused")
    if op == "stage-allow" { exit(0) }
    key(49)
    Thread.sleep(forTimeInterval: 0.4)
    if op == "late-allow" {
      let updated = (attr(popup, "AXChildren") as? [AXUIElement] ?? []).flatMap { tree($0) }
      require(
        verifiedPopups() == [popup]
          && updated.contains {
            role($0) == "AXStaticText" && label($0).contains("No open sessions")
          }, "late Allow was not visibly rejected")
    }
    if verifiedPopups() == [popup] { key(53) }
    Thread.sleep(forTimeInterval: 0.2)
    exit(0)
  }
}
require(false, "approval scope mismatch")
