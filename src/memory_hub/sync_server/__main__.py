"""Offline administration and single-process HTTP startup."""
import argparse
import json

import uvicorn

from .app import create_app
from .backup import online_backup, rotate
from .store import ServerStore


def main():
    parser = argparse.ArgumentParser(description='Independent Memory Hub sync server')
    parser.add_argument('--database', required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8766)
    pair = commands.add_parser('pair')
    pair.add_argument('--account', required=True)
    pair.add_argument('--project', action='append')
    pair.add_argument('--ttl', type=int, default=300)
    commands.add_parser('revoke').add_argument('device_id')
    commands.add_parser('backup').add_argument('destination')
    rotation = commands.add_parser('backup-rotate')
    rotation.add_argument('directory')
    rotation.add_argument('--keep', type=int, required=True)
    commands.add_parser('restore').add_argument('source')
    commands.add_parser('cleanup')
    commands.add_parser('resume').add_argument('--deletions-reconciled', action='store_true', required=True)
    args = parser.parse_args()
    if args.command == 'backup-rotate':
        if args.keep < 1:
            parser.error('--keep must be positive')
        print(rotate(args.database, args.directory, args.keep))
        return
    if args.command == 'backup':
        online_backup(args.database, args.destination)
        return
    if args.command == 'restore':
        ServerStore.restore(args.database, args.source)
        return
    with ServerStore(args.database) as store:
        if args.command == 'serve':
            uvicorn.run(create_app(store), host=args.host, port=args.port, workers=1)
        elif args.command == 'pair':
            print(json.dumps({'pairing_code': store.create_pairing(args.account, args.project, args.ttl)}))
        elif args.command == 'revoke':
            store.revoke(args.device_id)
        elif args.command == 'cleanup':
            store.cleanup()
        elif args.command == 'resume':
            store.resume()


if __name__ == '__main__':
    main()
