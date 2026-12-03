"""A local scenario does not acquire a stand."""

from ..ports import stand


class NoneStand:
    def allocate(self, run, head, resources):
        return None

    def extend(self, id):
        return None

    def release(self, id):
        return "released"

    def status(self, id):
        return "gone"


@stand.register("none")
def build(options):
    return NoneStand()
