-- How often each page was opened, by New York day and device (app/use/); nothing else is kept.
CREATE TABLE IF NOT EXISTS page_opens (
    day     DATE NOT NULL,
    page    TEXT NOT NULL,
    device  TEXT NOT NULL CHECK (device IN ('phone', 'pc', 'wall')),
    opens   INTEGER NOT NULL,
    PRIMARY KEY (day, page, device)
);
