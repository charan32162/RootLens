import unittest

from tests.contract.contracts import AuditSinkContract, KeyValueContract, QueueContract, RepositoryContract
from rootlens.adapters.memory import InMemoryAuditSink, InMemoryKeyValueStore, InMemoryQueue, InMemoryRepository
from rootlens.runtime import SimClock


class TestMemoryRepository(RepositoryContract, unittest.TestCase):
    def make_repo(self):
        return InMemoryRepository()


class TestMemoryKV(KeyValueContract, unittest.TestCase):
    def make_kv(self):
        c = SimClock()
        return InMemoryKeyValueStore(c), c.advance


class TestMemoryQueue(QueueContract, unittest.TestCase):
    def make_queue(self):
        return InMemoryQueue()


class TestMemoryAuditSink(AuditSinkContract, unittest.TestCase):
    def make_sink(self):
        return InMemoryAuditSink()


if __name__ == "__main__":
    unittest.main()
