# The free-lane egress scrub guards every provider-bound prompt: agentflow_free.client
# fails closed until free_egress.register() installs it as the egress hook (the free
# package cannot import the loop, the architecture ratchet refuses the edge). The hook is
# installed when agentflow_free.client is first imported (see egress_boot), not here, so
# `import agentflow_loop` stays light.
from agentflow_loop import egress_boot
egress_boot.install()
