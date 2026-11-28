"""Look people up in macOS Contacts (name or nickname -> emails, phones)."""

from __future__ import annotations

from ..runtime import tool
from ..core.shell import run_subprocess as _run_subprocess

# The query is passed as argv, never interpolated into the script.
_SCRIPT = """
on run argv
    set q to item 1 of argv
    set out to {}
    tell application "Contacts"
        try
            set ps to (every person whose name contains q or nickname contains q)
        on error
            set ps to (every person whose name contains q)
        end try
        if (count of ps) > 5 then set ps to items 1 thru 5 of ps
        set AppleScript's text item delimiters to ", "
        repeat with p in ps
            set em to (value of every email of p) as text
            set ph to (value of every phone of p) as text
            set end of out to (name of p) & " | email: " & em & " | phone: " & ph
        end repeat
    end tell
    set AppleScript's text item delimiters to linefeed
    return out as text
end run
"""


@tool(
    name="contacts_search",
    description=(
        "Find a person in the user's macOS Contacts by name or nickname and return "
        "their email addresses and phone numbers. Use before mail_send when the user "
        "names a person instead of giving an address."
    ),
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string", "description": "Full or partial name, e.g. 'Marie' or 'Dupont'"}},
        "required": ["name"],
    },
)
async def contacts_search(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return "Error: name is required."
    proc = await _run_subprocess(["osascript", "-e", _SCRIPT, name], timeout=15)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if "-1743" in err or "not allowed" in err.lower():
            return (
                "Error: no permission to read Contacts. Allow it in System Settings -> "
                "Privacy & Security -> Contacts for the app running JARVIS."
            )
        return f"Error reading Contacts: {err}"
    out = (proc.stdout or "").strip()
    return out or f"No contact found matching '{name}'."
