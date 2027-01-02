"""Helios 2026 P-521 elliptic-curve ElGamal datatypes."""

from helios.datatypes.factory import build_ec_family

globals().update(build_ec_family('2026/p521', 'P-521'))
