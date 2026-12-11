"""
python manage.py load_fuel_stations

Loads data/fuel-prices.csv into the database. The CSV has no coordinates, so each
station is placed at the centre of its city, taken from data/uscities.csv.
Safe to run again: it replaces all stations.
"""
import csv
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from fuelroute.models import FuelStation
from fuelroute.services.geocode import find_city
from fuelroute.services.stations import reset_station_index


class Command(BaseCommand):
    help = "Load the fuel price CSV into the database, placing each station at its city's centre."

    def add_arguments(self, parser):
        parser.add_argument("--csv", default=str(settings.FUEL_PRICES_CSV), help="Path to the fuel prices CSV")

    def handle(self, *args, **options):
        stations = {}  # opis_id -> FuelStation
        skipped = []

        with open(options["csv"], newline="", encoding="utf-8") as file:
            for row in csv.DictReader(file):
                station, problem = self.station_from_row(row)
                if problem:
                    skipped.append(f"{row.get('opis_id')}: {problem}")
                    continue

                # If the same station appears twice, keep the lower price.
                existing = stations.get(station.opis_id)
                if existing is None or station.price < existing.price:
                    stations[station.opis_id] = station

        with transaction.atomic():
            FuelStation.objects.all().delete()
            FuelStation.objects.bulk_create(stations.values(), batch_size=1000)
        reset_station_index()

        for line in skipped:
            self.stderr.write(f"  skipped {line}")
        self.stdout.write(self.style.SUCCESS(f"Loaded {len(stations)} fuel stations ({len(skipped)} skipped)."))

    def station_from_row(self, row):
        """Return (FuelStation, None) or (None, reason it was skipped)."""
        try:
            opis_id = int(row["opis_id"])
            price = Decimal(row["price"].strip())
        except (KeyError, ValueError, InvalidOperation):
            return None, "bad id or price"

        coordinates = find_city(row["city"], row["state"])
        if coordinates is None:
            return None, f"unknown city {row['city']}, {row['state']}"

        rack_id = row.get("rack_id", "").strip()
        station = FuelStation(
            opis_id=opis_id,
            name=row["name"].strip(),
            address=row["address"].strip(),
            city=row["city"].strip(),
            state=row["state"].strip().upper(),
            rack_id=int(rack_id) if rack_id.isdigit() else None,
            price=price,
            lat=coordinates[0],
            lng=coordinates[1],
        )
        return station, None
