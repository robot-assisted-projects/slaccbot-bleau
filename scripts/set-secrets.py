"""Run on the Docker host. Secret file contents never enter Git or shell history."""

import tempfile
from getpass import getpass
from pathlib import Path


def save(name, prompt, prefix=""):
    value = getpass(prompt + " (Enter to skip): ").strip()
    if not value:
        return
    if not value.startswith(prefix) or any(c.isspace() for c in value):
        raise SystemExit(f"Invalid {name} format")
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False) as temp:
        temp.write(value)
    path = Path(temp.name)
    # Compose bind-mounts individual secrets into non-root containers.
    # Only the owner can traverse the containing directory on the host.
    path.chmod(0o444)
    path.replace(directory / name)


directory = Path(__file__).resolve().parents[1] / "secrets"
directory.mkdir(mode=0o700, exist_ok=True)
directory.chmod(0o700)
save("slack_bot", "Bot token (xoxb-...)", "xoxb-")
save("slack_app", "App token (xapp-..., connections:write)", "xapp-")
save("github", "robot-assistant repo-scoped GitHub token")
save("model_key", "Dedicated DeepSeek API key for Pi")
print("Recreate affected services to pick up changed secrets.")
