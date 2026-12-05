# Copyright (c) 2020, Frappe and Contributors
# See license.txt

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from erpnext_shipping.erpnext_shipping.doctype.sendcloud.sendcloud import SendCloudUtils
from erpnext_shipping.erpnext_shipping.shipping import create_shipment, fetch_shipping_rates

REQUESTS_POST = "erpnext_shipping.erpnext_shipping.doctype.sendcloud.sendcloud.requests.post"


def shipping_option(code, carrier, name, quotes, quote_error=None):
	return {
		"code": code,
		"name": name,
		"carrier": {"code": carrier.lower(), "name": carrier},
		"quotes": quotes,
		"quote_error": quote_error,
	}


PRICED_OPTION = shipping_option(
	"dhl:paket",
	"DHL",
	"DHL Paket",
	quotes=[{"price": {"total": {"value": "5.90", "currency": "EUR"}}}],
)
UNPRICED_OPTION = shipping_option(
	"ups:standard",
	"UPS",
	"UPS Standard",
	quotes=[],
	quote_error={
		"code": "no_price_for_route",
		"title": "Price missing",
		"description": "No price is available for this route.",
	},
)


class TestSendCloud(FrappeTestCase):
	def setUp(self):
		frappe.db.set_single_value("LetMeShip", "enabled", 0)
		settings = frappe.get_single("SendCloud")
		settings.enabled = 1
		settings.api_key = "test-key"
		settings.api_secret = "test-secret"
		settings.use_party_name_as_company_name = 0
		settings.use_multicollo = 0
		settings.save()

	def make_address(self, title):
		# ERPNext renders the address on save, which needs an Address Template
		if not frappe.db.exists("Address Template", "Germany"):
			frappe.get_doc({"doctype": "Address Template", "country": "Germany"}).insert()

		return frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": title,
				"address_type": "Shipping",
				"address_line1": "Teststrasse 1",
				"city": "Berlin",
				"pincode": "10115",
				"country": "Germany",
			}
		).insert()

	def test_unpriced_options_are_returned_with_reason(self):
		pickup_address = self.make_address("Test Pickup")
		delivery_address = self.make_address("Test Delivery")
		response = MagicMock()
		response.json.return_value = {"data": [UNPRICED_OPTION, PRICED_OPTION]}

		with patch(REQUESTS_POST, return_value=response):
			services = fetch_shipping_rates(
				pickup_from_type="Company",
				delivery_to_type="Customer",
				pickup_address_name=pickup_address.name,
				delivery_address_name=delivery_address.name,
				parcels=json.dumps([{"weight": 1, "count": 1}]),
				description_of_content="Test",
				pickup_date="2026-01-01",
				value_of_goods=10,
			)

		service_names = [service.service_name for service in services]
		self.assertEqual(service_names, ["DHL Paket", "UPS Standard"])

		unpriced_service = services[1]
		self.assertIsNone(unpriced_service.get("total_price"))
		self.assertEqual(unpriced_service.quote_error_title, "Price missing")
		self.assertEqual(unpriced_service.quote_error_description, "No price is available for this route.")

	def test_multicollo_rates_are_fetched_for_all_parcels(self):
		frappe.db.set_single_value("SendCloud", "use_multicollo", 1)
		# SendCloud returns one quote per parcel, and only the options that can book all parcels together
		response = MagicMock()
		response.json.return_value = {
			"data": [
				shipping_option(
					"dpd:classic",
					"DPD",
					"DPD Business",
					quotes=[
						{"price": {"total": {"value": "7.73", "currency": "EUR"}}},
						{"price": {"total": {"value": "10.93", "currency": "EUR"}}},
					],
				)
			]
		}

		with patch(REQUESTS_POST, return_value=response) as post:
			services = self.fetch_rates(
				[
					{"weight": 2, "count": 1},
					{"weight": 15, "length": 30, "width": 20, "height": 10, "count": 1},
				]
			)

		post.assert_called_once()
		parcels = post.call_args.kwargs["json"]["parcels"]
		self.assertEqual([parcel["weight"]["value"] for parcel in parcels], [2, 15])
		self.assertNotIn("dimensions", parcels[0])
		self.assertEqual(parcels[1]["dimensions"]["length"], 30)

		self.assertEqual(len(services), 1)
		self.assertTrue(services[0].multicollo)
		self.assertEqual(services[0].total_price, 18.66)

	def test_no_multicollo_rates_without_setting(self):
		response = MagicMock()
		response.json.return_value = {"data": [PRICED_OPTION]}

		with patch(REQUESTS_POST, return_value=response) as post:
			services = self.fetch_rates([{"weight": 2, "count": 2}])

		self.assertEqual(len(post.call_args.kwargs["json"]["parcels"]), 1)
		self.assertFalse(services[0].multicollo)
		self.assertEqual(services[0].total_price, 11.8)

	def fetch_rates(self, parcels):
		pickup_address = self.make_address("Test Pickup")
		delivery_address = self.make_address("Test Delivery")
		return fetch_shipping_rates(
			pickup_from_type="Company",
			delivery_to_type="Customer",
			pickup_address_name=pickup_address.name,
			delivery_address_name=delivery_address.name,
			parcels=json.dumps(parcels),
			description_of_content="Test",
			pickup_date="2026-01-01",
			value_of_goods=10,
		)

	def test_unpriced_service_cannot_be_booked(self):
		service_data = json.dumps(
			{
				"service_provider": "SendCloud",
				"carrier": "UPS",
				"service_name": "UPS Standard",
				"service_id": "ups:standard",
			}
		)

		with patch(REQUESTS_POST) as post, self.assertRaises(frappe.ValidationError):
			create_shipment(
				shipment="does-not-matter",
				pickup_from_type="Company",
				delivery_to_type="Customer",
				pickup_address_name="does-not-matter",
				delivery_address_name="does-not-matter",
				shipment_parcel="[]",
				description_of_content="Test",
				pickup_date="2026-01-01",
				value_of_goods=10,
				service_data=service_data,
			)

		post.assert_not_called()

	def test_label_uses_address_title_by_default(self):
		company_name = self.announce_and_get_company_name(delivery_company_name="Kunde GmbH")
		self.assertEqual(company_name, "Kunde GmbH-Shipping")

	def test_label_uses_party_name_when_enabled(self):
		frappe.db.set_single_value("SendCloud", "use_party_name_as_company_name", 1)
		company_name = self.announce_and_get_company_name(delivery_company_name="Kunde GmbH")
		self.assertEqual(company_name, "Kunde GmbH")

	def test_label_falls_back_to_address_title_without_party(self):
		frappe.db.set_single_value("SendCloud", "use_party_name_as_company_name", 1)
		company_name = self.announce_and_get_company_name(delivery_company_name=None)
		self.assertEqual(company_name, "Kunde GmbH-Shipping")

	def test_multicollo_announces_all_parcels_as_one_shipment(self):
		response = MagicMock()
		response.json.return_value = {
			"data": {"parcels": [{"id": 1, "tracking_number": "1Z1"}, {"id": 2, "tracking_number": "1Z2"}]}
		}

		post, shipment_info = self.announce(multicollo=True, parcel_count=2, response=response)

		post.assert_called_once()
		parcels = post.call_args.kwargs["json"]["parcels"]
		self.assertEqual([parcel["order_number"] for parcel in parcels], ["SHIP-0001-1", "SHIP-0001-2"])
		self.assertEqual(shipment_info["shipment_id"], "1, 2")
		self.assertEqual(shipment_info["awb_number"], "1Z1, 1Z2")

	def test_parcels_are_announced_separately_without_multicollo(self):
		post, shipment_info = self.announce(multicollo=False, parcel_count=2)

		self.assertEqual(post.call_count, 2)
		for call in post.call_args_list:
			self.assertEqual(len(call.kwargs["json"]["parcels"]), 1)
		self.assertEqual(shipment_info["shipment_id"], "1, 1")

	def announce_and_get_company_name(self, delivery_company_name):
		post, _shipment_info = self.announce(delivery_company_name=delivery_company_name)
		payload = post.call_args.kwargs["json"]
		return payload["to_address"]["company_name"]

	def announce(self, delivery_company_name="Kunde GmbH", multicollo=False, parcel_count=1, response=None):
		"""Announce a shipment with a mocked SendCloud API and return the mocked post and the result."""
		delivery_address = frappe._dict(
			address_title="Kunde GmbH-Shipping",
			address_line1="Lieferweg 2",
			pincode="20095",
			city="Hamburg",
			country_code="de",
		)
		pickup_address = frappe._dict(
			address_title="Test Pickup",
			address_line1="Teststrasse 1",
			pincode="10115",
			city="Berlin",
			country_code="de",
		)
		contact = frappe._dict(first_name="Erika", last_name="Muster", phone="+49 30 1234", email_id="")
		service_info = {
			"carrier": "UPS",
			"service_name": "UPS Standard",
			"service_id": "ups:standard",
			"total_price": 9.5,
			"multicollo": multicollo,
		}
		if response is None:
			response = MagicMock()
			response.json.return_value = {"data": {"parcels": [{"id": 1, "tracking_number": "1Z"}]}}

		with patch(REQUESTS_POST, return_value=response) as post:
			shipment_info = SendCloudUtils().create_shipment(
				shipment="SHIP-0001",
				pickup_address=pickup_address,
				pickup_contact=contact,
				delivery_address=delivery_address,
				delivery_company_name=delivery_company_name,
				delivery_contact=contact,
				service_info=service_info,
				shipment_parcel=json.dumps([{"weight": 1, "count": parcel_count}]),
			)

		return post, shipment_info
