import logging


def public_fields(record):
    logging.info("Карточка для публикации: %s", record)
    return {key: value for key, value in record.items() if key != "contact"}
