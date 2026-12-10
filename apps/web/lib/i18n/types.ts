/** A catalog entry: plain text, or one form per plural category (picked by the `count` param). */
export type Message = string | { one: string; other: string }

export type Catalog = Record<string, Message>
