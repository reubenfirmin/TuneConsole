import numpy as np


def _seed(s):
    with s.conn:
        s.conn.executemany('INSERT INTO recordings(identity_key) VALUES (?)',
                          [(key,) for key in ('a|artist', 'b|artist', 'a|x', 'b|x')])
    return s


def test_content_vectors_round_trip(store):
    s = _seed(store)
    assert s.rec_model.rec_content_vectors_count() == 0
    v = np.ones(4, dtype=np.float32)
    s.rec_model.replace_rec_content_vectors([("a|artist", v.tobytes()), ("b|artist", v.tobytes())])
    assert s.rec_model.rec_content_vectors_count() == 2
    got = dict(s.rec_model.get_rec_content_vectors())
    assert set(got) == {"a|artist", "b|artist"}
    assert np.frombuffer(got["a|artist"], dtype=np.float32).tolist() == [1, 1, 1, 1]


def test_content_vectors_replace_is_atomic(store):
    s = _seed(store)
    s.rec_model.replace_rec_content_vectors([("a|x", b"\x00\x00\x00\x00")])
    s.rec_model.replace_rec_content_vectors([("b|x", b"\x00\x00\x00\x00")])
    assert [k for k, _ in s.rec_model.get_rec_content_vectors()] == ["b|x"]
