def parse_number(raw):
    return int(raw)

def load(rows):
    return [parse_number(x) for x in rows]
