import os

from .app import create_app

if __name__ == "__main__":
    port = int(os.environ.get("DEVSERVER_PORT", 5055))
    print(f"devserver: CRM API + website on http://127.0.0.1:{port}  (token: DEVSERVER_TOKEN, default 'dev-token')")
    create_app().run(host="127.0.0.1", port=port, debug=False, threaded=True)
