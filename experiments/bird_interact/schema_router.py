"""Route the official simulator's fixed internal schema URL to its task slot."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener


def main(run):
    config = json.loads((run / 'runtime.json').read_text())
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            body = b'{"state":"ready","purpose":"official_schema_routing_only"}'
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            matches = []
            for index, port in enumerate(config['service_ports'], 1):
                active = run / f'active-worker-{index:02}.json'
                if active.exists() and json.loads(active.read_text())['task_id'] == payload['task_id']:
                    matches.append(port)
            if len(matches) > 1:
                self.send_error(409, 'Task isolation violation')
                return
            ports = matches or config['service_ports']
            opener = build_opener(ProxyHandler({}))
            for port in ports:
                try:
                    request = Request(f'http://127.0.0.1:{port}/db/schema', json.dumps(payload).encode(),
                                      headers={'Content-Type': 'application/json'})
                    with opener.open(request, timeout=5) as response:
                        body = response.read()
                    if not json.loads(body).get('schema') or json.loads(body)['schema'] == 'Schema not available':
                        continue
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(body)
                    return
                except Exception:
                    continue
            self.send_error(503, 'No initialized schema for task')
    ThreadingHTTPServer(('127.0.0.1', 6002), Handler).serve_forever()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--run-root', type=Path, required=True)
    main(parser.parse_args().run_root)
