import sqlite3


def test_snapshot_is_a_consistent_copy_made_once_a_day(client, tmp_path):
    from conftest import setup_admin
    from app import backup
    setup_admin(client)
    name = backup.snapshot(now=1790000000)
    assert name and backup.snapshot(now=1790000000) is None
    con = sqlite3.connect(tmp_path / "backups" / name)
    assert con.execute("SELECT handle FROM users").fetchall() == [("mikolas",)]
    assert ((tmp_path / "backups" / name).stat().st_mode & 0o077) == 0


def test_nothing_before_the_first_admin(client, tmp_path):
    """An empty snapshot of today would sort first on a rebuilt host's restore page (HMC#34)."""
    from app import backup
    assert backup.snapshot(now=1790000000) is None
    assert not list((tmp_path / "backups").glob("*.sqlite"))


def test_hand_made_copies_neither_count_nor_go(client, tmp_path):
    """`hmc-pre-*.sqlite` sorts after every date: it must not take a daily slot, and is never pruned."""
    from conftest import setup_admin
    from app import backup
    setup_admin(client)
    (tmp_path / "backups").mkdir(exist_ok=True)
    (tmp_path / "backups" / "hmc-pre-v090.sqlite").write_bytes(b"")
    for day in range(10):
        backup.snapshot(now=1790000000 + day * 86400)
    assert len(list((tmp_path / "backups").glob(backup.DAILY))) == 7
    assert (tmp_path / "backups" / "hmc-pre-v090.sqlite").exists()
