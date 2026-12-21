"""The hub: one process for each user that keeps the machines and the connections to them."""

# The version of the channel between the hub and its clients (control.py). A hub works with older clients as long as
# this number stays the same. How a client enters and how it asks a hub to retire never change.
API = 1
