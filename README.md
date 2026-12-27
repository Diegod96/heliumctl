# heliumctl

An independent, macOS-first CLI for controlling [Helium](https://github.com/imputnet/helium) from a terminal or coding agent.

**Status** · Design reviewed. No executable or browser extension is available yet.

## What it should do

Give each agent a background tab in a profile the user chooses. The agent can inspect a page, act on a control, check the result, and close its own tab while the user keeps working. The user can see what the agent can access and stop it from the browser.

The command vocabulary follows [Ardia’s browser CLI](https://ardia.dev/cli/). A typical task would open a page, run `browse snapshot -i`, select an element such as `@e1`, click it, and check the destination. A session can borrow an existing tab only after explicit approval. Closing the session must leave borrowed tabs open.

## How it should work

A TypeScript Manifest V3 extension in each participating profile initiates a Native Messaging connection. A single Rust executable acts as both the CLI and the native host. A private Unix socket connects commands to the paired profile. The extension grants access to specific tabs and origins, uses the debugger API for page actions, and handles revocation.

The design keeps browser-wide remote debugging off. It targets the stock browser and requires no Ardia installation. Profile and tab boundaries protect cooperating agents. Mutually untrusted agents need separate OS accounts.

## First proof

Use two disposable profiles and a local test page with independent counters. A successful run changes the intended page exactly once, leaves the other profile and foreground tab untouched, and prevents further input after Stop. Background capture, native host discovery, and Stop behavior still require live verification.

The reviewed implementation plan and remaining design questions are in the T3 Code master thread. The local planning copy is excluded from Git.

## References

- [Helium browser and platform sources](https://github.com/imputnet/helium)
- [Ardia browser](https://github.com/ardia-browser/ardia) and [CLI source](https://github.com/ardia-browser/plugins/tree/cli-v0.11.0/plugins/cli)
- [Native Messaging](https://developer.chrome.com/docs/extensions/develop/concepts/native-messaging) and [extension debugger API](https://developer.chrome.com/docs/extensions/reference/api/debugger)
