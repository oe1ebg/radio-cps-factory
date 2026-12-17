# Discoveries policy

The discoveries step reads the default policy first and this file after it. The default asks what a maintainer would want on the list. This project files only what is severe. Where the two differ, this file wins.

The test: would the maintainer interrupt planned work for this? If not, drop it.

**File** a fault only when you reproduced it or read it in the code, and it does one of these:

- It loses or corrupts stored data, or produces a file, print or result that is wrong or unusable.
- It stops a person from finishing a task, with no other way to do it.
- It crashes a run, or makes a run do the wrong work without a message.
- It opens a gap in a gate, a protected path, a secret or a radio-safety rule.
- A required check does not run, or fails on every build for a reason outside the change.
- It breaks a licence or a legal duty.

Two reports with one cause are one item. There is no limit on the number, and no collected item for the rest.

**Drop** everything else, also when it is real: wording, layout, focus, inconvenience with a way around it, outdated documentation, missing tests without a fault behind them, refactoring wishes and ideas. Name each one in the result with one line of reason.

**Hold** only a possible severe fault that you could not confirm. Say what would confirm it.

A project's quality baseline, for example WCAG 2.2 AA, applies to what a change touches. An older fault against it is filed only when it passes the list above.

An item that a maintainer closed as not planned is decided. Do not file it again, unless the fault now passes the list above.

Most runs file nothing.
