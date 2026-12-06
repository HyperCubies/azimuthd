"""Reserved native quote operation and outbox namespace."""
FORWARD_OPERATIONS = frozenset({'forward.search', 'forward.quote'})
FORWARD_DENIED = 'forward_not_authorized'
FORWARD_PART_PREFIX = 'qq:native-quote:'
FORWARD_KEY_PREFIX = 'qq:native-quote:'
