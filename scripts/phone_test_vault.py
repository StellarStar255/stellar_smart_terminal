"""Process-local credential store for synthetic phone peers only."""


class TestVault:
    def __init__(self):
        self.items = {}

    def get_password(self, service, username):
        return self.items.get((service, username))

    def set_password(self, service, username, secret):
        self.items[service, username] = secret

    def delete_password(self, service, username):
        del self.items[service, username]
