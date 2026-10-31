"""Public task identifiers for the archived 60-task development cohort."""

FAMILIES = (
    'spider__apartment_rentals__01238', 'spider__assets_maintenance__03133',
    'spider__assets_maintenance__03144', 'spider__cre_Theme_park__05916',
    'spider__cre_Theme_park__05921', 'spider__customer_complaints__05794',
    'spider__entrepreneur__02274', 'spider__epinions_1__01700',
    'spider__flight_company__06376', 'spider__gymnast__01754',
    'spider__mountain_photos__03717', 'spider__sports_competition__03356',
    'spider__store_1__00543', 'spider__store_1__00544', 'spider__workshop_paper__05833',
)


def task_ids():
    return [family + '/l' + str(level) for family in FAMILIES for level in range(4)]
