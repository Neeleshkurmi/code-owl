import io
import tarfile

import chromadb
import pytest

from app.services.diff_parser import DiffParser
from app.services.rag.chunker import chunk_file
from app.services.rag.indexer import RepositoryIndexer, read_archive
from app.services.rag.retriever import CodebaseContext
from app.services.rag.store import CodeStore
from tests.test_diff import git_diff

PRICING = '''TAX = load_tax()

class Cart:
    currency = "EUR"

    def total(self, items):
        return apply_discount(sum(items))

def apply_discount(amount):
    return amount * 0.9
'''
CHECKOUT = '''from pricing import Cart

def checkout(cart, items):
    amount = cart.total(items)
    return charge(amount)
'''
WEB = '''export const showTotal = async (cart) => {
  const value = await fetchTotal(cart.id);
  return render(value);
};
class View { open() { showTotal(this.cart); } }
'''


class FakeEmbedding:
    def __init__(self):
        self.count = 0

    def __call__(self, texts):
        self.count += len(texts)
        return [[float(len(t) % 7), float(t.count("a")), 1.0] for t in texts]


def archive(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(f"acme-shop-abc/{name}")
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


FILES = {
    "pricing.py": PRICING, "checkout.py": CHECKOUT, "web/view.ts": WEB,
    "node_modules/x/index.js": "function no() {}", "README.md": "hi",
}  # fmt: skip


@pytest.fixture
def store():
    client = chromadb.EphemeralClient()
    for collection in client.list_collections():
        client.delete_collection(collection.name)
    return CodeStore(client, FakeEmbedding())


def test_python_chunks():
    chunks = {c.name: c for c in chunk_file("pricing.py", PRICING.encode())}
    assert set(chunks) == {"", "Cart", "Cart.total", "apply_discount"}
    assert chunks["Cart.total"].calls == ("apply_discount", "sum")
    assert (chunks["Cart.total"].start, chunks["Cart.total"].end) == (6, 7)
    assert "currency" in chunks["Cart"].text and "def total" not in chunks["Cart"].text
    assert chunks[""].calls == ("load_tax",)


def test_typescript_chunks():
    chunks = {c.name: c for c in chunk_file("web/view.ts", WEB.encode())}
    assert chunks["showTotal"].calls == ("fetchTotal", "render")
    assert chunks["View.open"].calls == ("showTotal",)


def test_deeply_nested_code_does_not_crash():
    assert chunk_file("deep.py", b"x = " + b"(" * 5000 + b"1" + b")" * 5000) is not None


def test_finds_callers_and_definitions(store):
    store.sync(1, "s1", read_archive(archive(FILES)))
    new = PRICING.replace("sum(items)", "sum(items) + 1").split("\n")
    hunks = DiffParser.parse(git_diff(PRICING.split("\n"), new, "pricing.py"))
    found = CodebaseContext(store, 1).find(hunks)
    labels = {(label, chunk.name) for label, chunk in found}
    assert ("calls total", "checkout") in labels
    assert ("definition of apply_discount", "apply_discount") in labels


def test_repositories_are_separate(store):
    store.sync(1, "s1", read_archive(archive(FILES)))
    assert store.definitions(2, "checkout", 5) == [] and store.similar(2, "checkout", 5) == []


def test_only_changed_code_is_embedded(store):
    store.sync(1, "s1", read_archive(archive(FILES)))
    before = store.embed.count
    changed = {**FILES, "pricing.py": "\n" + PRICING.replace("0.9", "0.8")}
    del changed["checkout.py"]
    counts = store.sync(1, "s2", read_archive(archive(changed)))
    assert store.embed.count - before == 1
    assert counts["deleted"] == 1 and store.indexed_sha(1) == "s2"
    assert store.definitions(1, "total", 5)[0].start == 7


def test_context_stays_inside_the_budget(store):
    store.sync(1, "s1", read_archive(archive(FILES)))
    context = CodebaseContext(store, 1)
    hunks = DiffParser.parse(git_diff([], ["total(1)", "checkout(2)"], "n.py"))
    assert len(context._render(context.find(hunks), 60).encode()) <= 180


async def test_indexes_once_per_commit(store, job):
    class Hub:
        downloads = 0

        async def download_archive(self, *_):
            self.downloads += 1
            return archive(FILES)

    hub = Hub()
    indexer = RepositoryIndexer(hub, store)
    await indexer.prepare(job, "s1")
    context = await indexer.prepare(job, "s1")
    assert hub.downloads == 1
    hunks = DiffParser.parse(git_diff([], ["apply_discount(3)"], "n.py"))
    assert "amount * 0.9" in await context.context_for(hunks, 500)


async def test_index_failure_is_not_fatal(store, job):
    class Hub:
        async def download_archive(self, *_):
            raise RuntimeError("down")

    assert await RepositoryIndexer(Hub(), store).prepare(job, "s1") is None
