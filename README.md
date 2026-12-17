# claude-rotator

Pick which account **Claude.app** is signed in to, without signing out and in by hand. Press **Cmd+Space**, type
`claude-rotator`, choose an account in the small window; Claude.app quits and reopens already signed in to it.

Nothing runs in the background: no agent, no daemon, no timer. It runs only while you use it, and a run takes
about 15 MB for well under a second. Your Code-tab session list is shared between the accounts, so every account
shows all your projects and chats. (Conversations, memory, CLAUDE.md and hooks live in `~/.claude` and never depend
on the account.)

## Install (once)

```bash
git clone https://github.com/kvharsha/claude-rotator.git
cd claude-rotator && ./install.sh
```

Needs macOS and Python 3.9+ (macOS's own is used). The installer copies the code to `~/.claude-rotator/app`, links
`~/.local/bin/claude-rotator` and creates the `claude-rotator` launcher app in `~/Applications`.

## Add your accounts

**Never use "Sign out" in Claude.app for this.** Signing out ends that login on Anthropic's side, so the saved copy
stops working. Use the picker instead:

1. Sign in to your first account in Claude.app. Open the picker, choose **＋ Save the account signed in now…** and name it.
2. Open the picker, choose **＋ Sign in to a new account…**. Claude.app reopens signed out (nothing is revoked).
3. Sign in to the next account, open the picker, **Save the account signed in now…**, name it. Repeat.

From then on, choosing an account switches without any login. When you switch away from an account its newest login
is saved again automatically.

## Commands

| Command | What it does |
|---|---|
| `claude-rotator` | the picker window (same as Cmd+Space → claude-rotator) |
| `claude-rotator list` | saved accounts, with `*` on the one signed in |
| `claude-rotator status` | who is signed in, whether Claude.app is running, and a warning if a switch was interrupted |
| `claude-rotator remove <name>` | forget an account (its saved files are moved aside, not deleted) |
| `claude-rotator recover [--yes]` | roll back an interrupted switch (does nothing if none is pending) |
| `claude-rotator restore [--yes]` | put back the newest safety backup of the login files (the current ones are kept first) |

## How it works

Claude.app keeps its login in `~/Library/Application Support/Claude` (the `oauth:tokenCache*` keys in `config.json`
plus Cookies / Network / Local Storage / Session Storage / IndexedDB / WebStorage / Partitions). A saved account is a copy
of those files, already encrypted by the app with its own Keychain key; this tool never handles a plain token.
Switching = quit Claude.app, store the outgoing account's newest files, put the other account's files in place, reopen, check.
The saved accounts are listed in `~/.claude-rotator/config.json` (name, account id, organisation id; no secrets).

## Safety

* Before every switch the current login is saved twice (its profile and a backup in `~/.claude-rotator/app-backups`,
  last 5 kept). A signed-in account that is not saved as an account goes to `app-unsaved-logins`, never pruned.
* The swap is journalled. If the process is killed halfway, every command refuses to continue and
  `claude-rotator recover` (or the picker's "Finish the interrupted switch" row) rolls the files back exactly.
  If a switch ever ends on a login screen, choose the account you were on from the picker: its saved login is untouched.
  A failed switch rolls itself back.
* The restart runs in a detached helper so it survives Claude.app closing; nothing is force-killed. If the app does not
  quit within about a minute, nothing is changed. macOS may ask once to let the picker (osascript) control Claude: choose Allow.
* It refuses to switch away from a signed-in account that is not saved, or while a sign-in is still being finished.
* Restarting Claude.app ends running Code sessions, including the one you may be typing in.

## The session list

Claude.app keeps the Code tab's sidebar list per account. Before every switch and when you save an account, the list
records are copied between your saved accounts' folders. It never deletes a record, never replaces one with an older
one (the record's own timestamps decide), backs up any record it replaces (last 5 kept in
`~/.claude-rotator/session-backups`), leaves files modified in the last 2 seconds alone, and never copies a session you deleted.

## Uninstall

`./uninstall.sh` (keeps saved accounts and backups) or `./uninstall.sh --purge` (asks you to type "delete").

## Tests

```bash
python3 -m unittest discover -s tests -t . -b
```

No test can show a real notification or dialog: the test package replaces the real `osascript` call and fails any test that reaches it.

## License

MIT. See [LICENSE](LICENSE).
