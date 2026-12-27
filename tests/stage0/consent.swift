// Test-only UI access. Use AXPress on verified native controls, never coordinate clicks.
import AppKit
import ApplicationServices
import Vision

func require(_ condition: Bool, _ message: String) {
  if !condition {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
  }
}

let args = CommandLine.arguments
require(args.count >= 2, "missing operation")
let op = args[1]
if op == "ocr" {
  require(args.count == 4, "expected image and marker")
  let request = VNRecognizeTextRequest()
  request.usesLanguageCorrection = false
  let handler = VNImageRequestHandler(url: URL(fileURLWithPath: args[2]))
  try handler.perform([request])
  let text = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }.joined(
    separator: " ")
  require(text.contains("Receipt") && text.contains(args[3]), "capture missing receipt marker")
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
let root = URL(fileURLWithPath: args[3]).standardizedFileURL
let ext = args[4]
let marker = args[5]
let alias = args[6]
let origin = args[7]
let code = args[8]
require(
  pid > 1 && root.deletingLastPathComponent().path == "/private/tmp"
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
let native = tree(win)
if op == "focus" {
  print(
    NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1,
    attr(win, "AXMain") as? Bool ?? false, attr(win, "AXMinimized") as? Bool ?? false)
  exit(0)
}
if op == "inspect" {
  for e in native where ["AXButton", "AXMenuButton"].contains(role(e)) { print(role(e), label(e)) }
  exit(0)
}
func buttons(_ elements: [AXUIElement], _ title: String) -> [AXUIElement] {
  elements.filter { ["AXButton", "AXMenuButton"].contains(role($0)) && label($0).contains(title) }
}
if op == "native-stop" {
  let warning = native.filter {
    label($0).contains(where: {
      $0.contains("heliumctl test") && $0.localizedCaseInsensitiveContains("debug")
    })
  }
  require(!warning.isEmpty, "no verified native warning")
  press(unique(buttons(native, "Stop"), "missing or ambiguous native Stop"))
  exit(0)
}
require(
  ["Allow", "Deny", "Stop"].contains(op)
    && code.range(of: "^[0-9a-f]{8}$", options: .regularExpression) != nil,
  "unknown consent request")
let pinned = buttons(native, "heliumctl test")
if pinned.isEmpty {
  press(unique(buttons(native, "Extensions"), "Extensions button unavailable"))
  Thread.sleep(forTimeInterval: 0.4)
  press(
    unique(buttons(windows().flatMap { tree($0) }, "heliumctl test"), "missing extension action"))
} else {
  press(unique(pinned, "ambiguous extension action"))
}
Thread.sleep(forTimeInterval: 0.6)
let popup = unique(
  windows().flatMap { tree($0) }.filter {
    role($0) == "AXWebArea"
      && (attr($0, "AXURL") as? URL)?.absoluteString == "chrome-extension://" + ext + "/popup.html"
  }, "missing verified approval popup")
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
  if nodes.contains(where: { label($0).contains(origin) }) && !buttons(nodes, op).isEmpty {
    require(
      nodes.filter {
        role($0) == "AXStaticText" && label($0).contains(where: { $0.contains(" • ") })
      }.count == 1, "ambiguous scope")
    press(unique(buttons(nodes, op), "ambiguous decision"))
    exit(0)
  }
}
require(false, "approval scope mismatch")
