""""""

from random import randint
from typing import TYPE_CHECKING

from . import Emulator, mc, mn


class PhysicalLockMixin(Emulator if TYPE_CHECKING else object):
    NAMESPACES_DEFAULT: "Emulator.NSDefault" = {
        mn.Appliance_Control_PhysicalLock: (
            Emulator.NSDefaultMode.MixOut,
            {mc.KEY_CHANNEL: 0, mc.KEY_ONOFF: 0},
        ),
    }

    def _scheduler(self):
        super()._scheduler()
        ns = mn.Appliance_Control_PhysicalLock
        for p_state in self.namespaces[ns][ns.key]:
            if randint(0, 10) == 0:
                self.update_namespace_state(
                    ns,
                    {
                        mc.KEY_CHANNEL: p_state[mc.KEY_CHANNEL],
                        mc.KEY_ONOFF: 1 - p_state[mc.KEY_ONOFF],
                    },
                )
