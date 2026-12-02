def average_non_negative(numbers):
    acc = 0.0
    seen = 0
    for entry in numbers:
        if entry >= 0:
            acc += entry
            seen += 1
    if seen == 0:
        return 0.0
    return acc / seen


def select_greater(numbers, cutoff):
    kept = []
    for elem in numbers:
        if elem > cutoff:
            kept.append(elem)
    return kept

