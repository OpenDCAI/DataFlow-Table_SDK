"""Bounded pages of explicitly requested cells; no calculation or inference."""
from openpyxl.utils.cell import get_column_letter


def normalize_focus(requests, bounds):
    from .workbook_evidence_store import _normalize_cell_request
    regions, seen = [], set()
    for value in requests:
        if '!' not in value:
            raise ValueError('focus_cells requires Sheet!A1 or Sheet!A1:B2: '+value)
        sheet, address = value.rsplit('!', 1)
        c1, r1, c2, r2 = bounds(address)
        identity = _normalize_cell_request(f'{sheet}!{get_column_letter(c1)}{r1}')
        if identity is None:raise ValueError('Invalid focus cell: '+value)
        sheet = identity[0]
        key = (sheet.casefold(), c1, r1, c2, r2)
        if key in seen:continue
        seen.add(key)
        regions.append({'sheet':sheet, 'address':f'{get_column_letter(c1)}{r1}:{get_column_letter(c2)}{r2}'
                        if (c1,r1)!=(c2,r2) else f'{get_column_letter(c1)}{r1}'})
    return regions


def page_regions(regions, offset, bounds, *, max_cells=512, max_regions=64):
    """Page in request order and row-major order without expanding whole ranges.

    Exact duplicate rectangles are normalized earlier. Overlapping rectangles
    retain their requested occurrences; no claim of unique-cell counting.
    """
    if type(offset) is not int or offset < 0:raise ValueError('Invalid focus page offset')
    selected, position, used = [], 0, 0
    for region in regions:
        c1,r1,c2,r2 = bounds(region['address']);width=c2-c1+1;size=width*(r2-r1+1)
        if offset >= position+size:position+=size;continue
        local=max(0,offset-position)
        while local<size and used<max_cells and len(selected)<max_regions:
            row,column=divmod(local,width)
            take=min(width-column,size-local,max_cells-used)
            # Combine complete rows in one rectangular read.
            height=1
            if column==0 and take==width:
                height=min(r2-r1+1-row,(max_cells-used)//width)
                take=width*height
            start=f'{get_column_letter(c1+column)}{r1+row}'
            end=f'{get_column_letter(c1+column+(take-1 if height==1 else width-1))}{r1+row+height-1}'
            selected.append({'sheet':region['sheet'],'address':start if start==end else start+':'+end})
            local+=take;used+=take
        if local<size or used>=max_cells or len(selected)>=max_regions:
            end=position+local
            total=sum((b[2]-b[0]+1)*(b[3]-b[1]+1) for b in (bounds(r['address']) for r in regions))
            return selected, end if end<total else None, used
        position+=size
    if offset>position:raise ValueError('Focus cursor exceeds requested scope')
    return selected,None,used
