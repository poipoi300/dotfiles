---
name: app-scripts
description: Use when writing or changing an app playbook or script under ~/.agents/apps, or any script, command-line wrapper, or desktop automation that signs in or handles a password, API key, one-time code, card, address, or other personal detail, and when a task seems to need a secret printed, pasted, or typed by the agent.
---

# App scripts that never show a secret

Whatever a script prints goes to the model provider. So an agent names a value by **reference**, and a script moves the value from its store to the program that uses it. The agent sees only that it worked. This covers passwords, keys, codes and cards, and personal details such as addresses, phone numbers and birth dates.

`apps` covers playbook format and lookup; `playbook vaultwarden zen-browser` lists the current commands.

## The contract

1. **Take references, not values.** Arguments are `vault:ID/field`, `identity:<field>`, `file:<path>`, or a bare vault item id.
2. **Fix the destination in the code.** The script decides which program, host or form receives the value, and checks that the item belongs to it: by the item's saved address, or by one exact item name where a program has no address. A command that sends any reference anywhere the caller likes only moves the leak.
3. **Never put a value in an argument.** Every process can read arguments, and harnesses log them. `tool --password "$(...)"` breaks this too. The one exception is a user name that a program accepts only as an argument: the script reads it from the item, so it still stays out of the agent's command and the playbook.
4. **Return an outcome or a handle.** Print `{"ok": true}`, an item id, a fingerprint or a path. Don't print the value, part of it, its length, or a masked form.
5. **Fail with fixed text.** Print a reason code and a sentence written in advance. Exception text, a child's stderr, server replies and verbose modes (`curl -v`, `set -x`) can all repeat the value, so capture them and report only the reason.
6. **Prove it.** A test plants a synthetic secret and searches everything the script emits (see "Test it").

When no command fits, extend the script that owns the destination. If that is too large for the task, file an issue and ask the user to do that one step. Reading the value yourself is not a fallback.

## Web apps

| Need | Use |
|---|---|
| Sign in on one form with user name and password | `zen fill ITEM_ID ...` |
| Any other field: a password page, a code, an address, a card | `zen put CSS REF`. If `zen --help` doesn't list `put`, it isn't built yet: hand that field to the user. Only an email-first page is different: type the user name as the `zen-browser` playbook says |
| A code only the user receives | T3's `request_secret` with `delivery: "file"`, then `file:<path>` as the reference |

- `zen type` and T3's `preview_*` tools are for text that is neither secret nor personal, because the agent writes that text.
- A filled field can still be read from the page. Don't screenshot it or read its text, and don't click "show password".

## Command-line and desktop apps

Use the first way that the program supports:

1. Its own credential helper, such as `vw git-credential` for git (`playbook vaultwarden`).
2. Standard input.
3. A file it reads: `gh auth login --with-token < FILE`, or a path in its config.
4. A variable for that one process.
5. The desktop keyring, for apps that read it: pipe the value into `secret-tool store --label=NAME ATTRIBUTE ATTRIBUTE_VALUE`. The attributes only name the entry.
6. Typing into a window: pipe the value into `wtype -`, only in a private compositor (AGENTS.md, "GUI testing").

```sh
# 2. standard input, for a program that has an option for it
vw exec ID --env P=password -- sh -c 'printf %s "$P" | env -u P docker login HOST -u USER --password-stdin'
# 4. a variable
vw exec ID --env API_KEY=password -- TOOL
```

- **Standard input:** `printf` is built into `sh`, so the value isn't in any argument. `echo` can alter it.
- **Files:** create them with mode 0600 in a new private folder outside any repository, pass the path, and delete them in a `finally` or `trap`, including after a failure.
- **Variables:** every child process inherits them. Give the value to one process and remove it for the rest (`env -u`, or an explicit `env=` in Python). Drop variables that turn on tracing, such as `DEBUG` and `NODE_OPTIONS`. `rbw` is the exception: `vw` explains why its environment stays whole.
- **Desktop apps:** prefer the app's config file, keyring or command-line sign-in to typing. Check that the right window has focus first. Never use the clipboard, since clipboard history keeps it.
- **Output:** a program that receives a value may print it. Capture its output, pick out by name the fields the agent needs (such as an order number), check their format, and print nothing else.
- **New keys:** when a program creates a secret, send its output straight to a 0600 file or `vw add --password-file`, and print the path or item id.

## Record it in APP.md

Give each operation one line in the playbook's command block, with the reference where a value would go and what comes back:

```sh
acme login --item ID          # sign in from the vault; prints {"ok": true}
acme ship --to identity:home  # address the parcel; prints the order number
```

Then add only what an agent needs to avoid reading the value itself: which item or field to use if that isn't obvious, what each refusal means, and what to do when the site or program asks for something the command doesn't cover. Never record a real value, user name or address, and never a line that prints a secret or puts `$(...)` around one.

## Test it

[scripts/leakcheck.py](scripts/leakcheck.py) makes synthetic secrets and finds them in output, whole, in part, or encoded:

```python
sys.path.insert(0, str(AGENTS / "skills/app-scripts/scripts"))
import leakcheck

secret = leakcheck.canary()                          # plant it in a fake vault or FILE
tool = leakcheck.recorder(bin_dir, "docker")         # stands in for the program that uses it
proc = subprocess.run([...], env={**env, "PATH": str(bin_dir)},  # only fakes, so a mistake can't reach the real vault
                      stdin=subprocess.DEVNULL, capture_output=True, timeout=20)  # open stdin would hang the recorder
call = tool.calls()[0]
self.assertEqual(call["stdin"], secret)              # it arrived; call["files"] holds files named in argv
self.assertEqual(leakcheck.find(secret, stdout=proc.stdout, stderr=proc.stderr,
                                argv=call["argv"], run_dir=Path(run_dir)), [])
```

Cover these cases:

- **Success:** the value reached the program, and only the program.
- **Failure:** the program exits with an error and repeats everything it was given on stderr (`recorder(..., echo=True, status=1)`); the item is locked or missing; the reference is malformed.
- **Wrong destination:** another host, form or window gets nothing, and the refusal doesn't show the value.
- **Leftovers:** the run folder, logs and temporary files hold no copy afterwards.

Break the script once so it prints the value, and watch the test fail. Use only synthetic secrets, reserved names such as `example.test`, and a fake vault program, never the user's vault.
