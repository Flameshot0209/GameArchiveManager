from game_archive_manager.core import maintenance_worker as m
from game_archive_manager.core.package_maintenance import _write_new


def worker(root, name):
    path=root/("GAM-update-worker-"+name*32)
    (path/"python").mkdir(parents=True)
    (path/"site").mkdir()
    (path/"python/python.exe").write_bytes(b"synthetic")
    (path/"site/code.py").write_bytes(b"synthetic")
    (path/"Recover-GAM.cmd").write_bytes(b"synthetic")
    files,dirs=m._worker_inventory(path)
    _write_new(path/"worker.json",{"format":1,"files":files,"directories":sorted(dirs)})
    return path


def test_only_exact_successful_update_worker_is_retired(tmp_path):
    good=worker(tmp_path,"a")
    failed=worker(tmp_path,"b")
    foreign=worker(tmp_path,"c")
    m._complete_worker(good)
    m._complete_worker(foreign)
    (foreign/"site/game.iso").write_bytes(b"game")
    m.cleanup_completed_workers(tmp_path)
    assert not good.exists()
    assert failed.exists()
    assert (foreign/"site/game.iso").read_bytes()==b"game"
