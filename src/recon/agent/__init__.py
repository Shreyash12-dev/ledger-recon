"""The model layer: providers, prompts, the response contract, validation and the cache.

Outside the pure core. Nothing in ``recon.engine``, ``recon.rules``,
``recon.breaks``, ``recon.money`` or ``recon.clock`` may import it. Nothing here
touches the database either; ``recon.run.triage`` stores what it decides.

The model never computes a number. It describes the engine's evidence and picks
one action from a closed list, and everything it returns is validated against
that evidence before anything is stored.
"""
