-- Таблица подписчиков
CREATE TABLE IF NOT EXISTS subscribers (
  email Utf8,
  name Utf8,
  created_at Int64,
  PRIMARY KEY (email)
);

-- Таблица мероприятий
CREATE TABLE IF NOT EXISTS events (
  event_id Utf8,
  title Utf8,
  event_ts Int64,
  location Utf8,
  description Utf8,
  created_at Int64,
  PRIMARY KEY (event_id)
);

-- Лог “отправок” (демонстрационный)
CREATE TABLE IF NOT EXISTS dispatch_log (
  id Utf8,
  email Utf8,
  event_id Utf8,
  sent_at Int64,
  PRIMARY KEY (id)
);


