"""Load the public corpus, service fixtures and current memory vectors."""

import argparse

from nimbus.agent import retrieval
from nimbus.storage import domain
from nimbus.storage.db import connect, init


def seed():
    init()
    with connect() as conn:
        domain.seed(conn, "live")
        print("Index", retrieval.index_documents(conn))
        print("Updated memory vectors", retrieval.rebuild_memory(conn, "live"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild-memory", action="store_true")
    if parser.parse_args().rebuild_memory:
        with connect() as conn:
            print("Updated memory vectors", retrieval.rebuild_memory(conn, "live"))
    else:
        seed()
