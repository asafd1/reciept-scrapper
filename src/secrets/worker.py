"""Private in-memory pipe protocol. Secret values must never be logged."""
import json
import sys
from uuid import uuid4

from . import connection


def main():
    connection._IN_WORKER = True
    updates = {}
    for line in sys.stdin:
        try:
            request = json.loads(line)
            account = request["account"]
            if account not in {"runtime", "candidate", "provisioning"}:
                raise ValueError
            operation = request["operation"]
            config_path = connection.Path(request["config_path"])
            with connection.credential_scope(account):
                if operation == "check":
                    result = connection.check_connection(config_path)
                elif operation == "get":
                    result = connection.get_secret(request["name"], config_path)
                elif operation == "prepare-update":
                    save = connection.prepare_json_secret_update(request["name"], config_path)
                    handle = str(uuid4())
                    updates[handle] = save
                    result = handle
                elif operation == "save-update":
                    save = updates.pop(request["handle"])
                    save(request["value"])
                    result = None
                else:
                    raise ValueError
            response = {"ok": True, "result": result}
        except connection.ConnectionCheckError as exc:
            response = {"ok": False, "error": str(exc)}
        except Exception:
            response = {"ok": False, "error": "BWS operation failed. Verify configuration and access permissions."}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
