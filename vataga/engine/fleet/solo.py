"""A daemon that runs every task locally."""
from .ports import Here


class Solo:
    def __init__(self, loaded, state, machine_file):
        pass

    def place(self, daemon, reference, begun): return Here()
    def send(self, daemon, reference, placement): raise AssertionError('solo cannot send tasks')
    def here(self, reference): return True
    def discovers(self, repository): return True
    def root_of(self, reference): return None
    def notifies(self): return True
    def tick(self, daemon): pass
    def start(self, daemon): pass
    def stop(self): pass
