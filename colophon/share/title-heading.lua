-- Copyright (C) 2026 Inkmirage
-- SPDX-License-Identifier: AGPL-3.0-or-later
--
-- ENDLEAF-R83-TITLE. Markdown input only. When the source has no title yet
-- (no YAML title, no --metadata title, no % title block) and its first block
-- is a level-1 heading, that heading becomes the document title and leaves
-- the body. Later level-1 headings stay numbered sections. A level-1 heading
-- that is not the first block is never taken.

function Pandoc(doc)
  if doc.meta.title ~= nil then
    return nil
  end
  local first = doc.blocks[1]
  if first == nil or first.t ~= "Header" or first.level ~= 1 then
    return nil
  end
  doc.meta.title = pandoc.MetaInlines(first.content)
  doc.blocks:remove(1)
  return doc
end
