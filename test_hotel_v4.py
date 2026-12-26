"""Offline regression tests. No real network, credentials or assessment runs."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import hotel_v4 as hotel


def room(number, clean=True, occupied=None, cleaner=False):
    return {"room": number, "floor": number//100,
            "type": {1:"single",2:"single",3:"double",4:"double",5:"family"}[number%100],
            "occupied_by": occupied,"clean": clean,"cleaner_inside": cleaner}


def booking(bid, typ="single", **kw):
    return {"booking_id":bid,"guest":f"Guest {bid}","room_type":typ,
            "step_free":False,"nights":1,"children":0,"comment":"","status":"booked",**kw}


class FakeAPI:
    hotel_time="09:00"
    def __init__(self):
        self.posts=[]
        self.events=[]
        self.rooms=[room(n) for n in [101,102,103,104,105,201,202,203,204,205,301,302,303,304,305,401,402,403,404,405]]
        self.bookings=[]
    def get(self,path):
        if path=="/rooms": return {"rooms":self.rooms,"hotel_time":self.hotel_time}
        if path=="/bookings": return {"bookings":self.bookings,"hotel_time":self.hotel_time}
        if path.startswith("/events"):
            after=int(path.split("=")[1])
            events=[e for e in self.events if e["event_id"]>after][:50]
            return {"events":events,"next":events[-1]["event_id"] if events else after,"hotel_time":self.hotel_time}
        return {"finished":False,"hotel_time":self.hotel_time}
    def post(self,path,**body):
        self.posts.append((path,body))
        if path=="/assign":
            for r in self.rooms:
                if r["occupied_by"]==body["booking_id"]:
                    r.update(occupied_by=None,clean=False)
            for r in self.rooms:
                if r["room"]==body["room"]:
                    assert r["clean"] and not r["occupied_by"] and not r["cleaner_inside"]
                    r["occupied_by"]=body["booking_id"]
        if path=="/clean":
            r=next(r for r in self.rooms if r["room"]==body["room"])
            assert not r["occupied_by"] and not r["clean"]
            r["cleaner_inside"]=True
        return {"success":True}
    def event(self,typ,**data):
        self.events.append({"event_id":len(self.events)+1,"type":typ,
                            "occurred_at":self.hotel_time,"data":data})


class HotelTests(unittest.TestCase):
    def setUp(self):
        self.api=FakeAPI()
        self.c=hotel.Controller(self.api)
        self.dir=tempfile.TemporaryDirectory()
        self.patcher=patch.object(hotel,"RUNTIME",Path(self.dir.name))
        self.patcher.start()
    def tearDown(self):
        self.patcher.stop()
        self.dir.cleanup()
    def sync(self):
        self.c.fetch_events()
        self.c.refresh_bookings()
        self.c.refresh_rooms()
    def test_inspection_multiple_rooms(self):
        self.c.notice("A safety inspector is coming. Rooms 305 and 401 must be empty and clean at 17:03 and stay that way for one hour. Guests in those rooms need to be moved.")
        self.assertEqual(self.c.blocked, {"305", "401"})
        self.assertEqual(self.c.clean_priority, {"305", "401"})
    def test_unknown_booking_safe_fallback(self):
        self.api.event("guest.arrived", booking_id="UNKNOWN")
        self.sync()
        self.c.handle_arrivals()
        self.assertEqual(self.api.posts,[])
        self.api.hotel_time="09:18"
        self.c.handle_arrivals()
        self.assertEqual(self.api.posts[0], ("/assign", {"booking_id":"UNKNOWN", "room":105}))
    def test_spanish_repair_and_lost_item(self):
        text="La ducha no funciona, sale muy poca agua."
        self.assertIn("room_problem", hotel.classify(text))
        self.assertTrue(hotel.needs_repair(text, hotel.classify(text)))
        self.assertIn("lost_property", hotel.classify("I left my black jacket in the breakfast area"))
    def test_grouped_report_recovers_five_missing_arrivals(self):
        ids=["B4605","B4614","B4639","B4671","B4627"]
        rows=[booking(ids[0],"double"),booking(ids[1],"single",step_free=True),
              booking(ids[2],"family"),booking(ids[3],"double"),booking(ids[4],"single")]
        report={"data":{"staying":[booking("B999")],"report":{"arrivals":rows[:3],"expected":rows[3:]}}}
        original=self.api.get
        def get(path):
            return report if path=="/bookings" else original(path)
        self.api.get=get
        for bid in ids: self.api.event("guest.arrived",booking_id=bid)
        self.sync()
        self.assertTrue(all(bid in self.c.bookings for bid in ids))
        self.c.handle_arrivals()
        assigned={body["booking_id"]:body["room"] for path,body in self.api.posts if path=="/assign"}
        self.assertEqual(set(assigned),set(ids))
        self.assertEqual(assigned[ids[1]]//100,1)
        self.assertEqual(assigned[ids[2]]%100,5)
        self.assertEqual(len(set(assigned.values())),5)

    def test_id_keyed_and_alias_records(self):
        payload={"report":{"B123":{"roomType":"double","stepFree":False,"guest":"A"},
                           "B124":{"room_type":"family","step_free":True}}}
        rows=hotel.booking_records(payload)
        self.assertEqual({r["booking_id"] for r in rows},{"B123","B124"})
        self.assertEqual(rows[0]["room_type"],"double")

    def test_partial_report_preserves_known_metadata(self):
        self.api.bookings=[booking("B1","double",step_free=True,comment="Floor 1")]
        self.c.refresh_bookings()
        self.api.bookings=[{"booking_id":"B1","room_type":None,"step_free":None,"comment":None}]
        self.c.refresh_bookings()
        b=self.c.bookings["B1"]
        self.assertEqual(b["room_type"],"double")
        self.assertTrue(b["step_free"])
        self.assertEqual(b["comment"],"Floor 1")

    def test_partial_known_accessibility_allows_family_other_floor(self):
        self.api.rooms=[room(105,occupied="X"),room(205),room(202)]
        self.api.bookings=[{"booking_id":"B1","step_free":False,"status":"expected"}]
        self.api.event("guest.arrived",booking_id="B1")
        self.sync()
        self.api.hotel_time="09:18"
        self.c.handle_arrivals()
        self.assertEqual(self.api.posts[0][1]["room"],205)

    def test_unknown_never_gets_incompatible_room(self):
        self.api.rooms=[room(105,occupied="X"),room(205),room(101)]
        self.api.event("guest.arrived",booking_id="B1")
        self.sync()
        self.api.hotel_time="09:18"
        self.c.handle_arrivals()
        self.assertEqual(self.api.posts,[])

    def test_matching_preserves_limited_accessible_family_room(self):
        self.api.rooms=[room(105),room(205),room(201)]
        self.api.bookings=[booking("B1","single"),booking("B2","family",step_free=True),
                           booking("B3","family")]
        for b in self.api.bookings: self.api.event("guest.arrived",booking_id=b["booking_id"])
        self.sync()
        self.c.handle_arrivals()
        assignments={v["booking_id"]:v["room"] for p,v in self.api.posts if p=="/assign"}
        self.assertEqual(assignments,{"B1":201,"B2":105,"B3":205})

    def test_wheelchair_comment_requires_first_floor(self):
        self.c.refresh_rooms()
        b=booking("B1",comment="My father uses a wheelchair.")
        self.assertEqual(self.c.choose_room(b)["floor"],1)

    def test_ampm_and_floor_limit(self):
        self.assertEqual(hotel.minute("6:35pm"),18*60+35)
        self.assertEqual(hotel.minute("12:05am"),5)
        self.assertEqual(hotel.minute("12:05pm"),725)
        self.c.refresh_rooms()
        b=booking("B1",comment="I am scared of heights, nothing above the second floor please.")
        self.assertLessEqual(self.c.choose_room(b)["floor"],2)

    def test_notice_hold_reopens_only_after_deadline_and_duration(self):
        self.c.refresh_rooms()
        self.c.notice("Rooms 305 and 401 must be empty and clean at 17:04 and stay that way for one hour.")
        self.api.hotel_time="18:03"
        self.c.release_notices()
        self.assertEqual(self.c.blocked,{"305","401"})
        self.api.hotel_time="18:04"
        self.c.release_notices()
        self.assertEqual(self.c.blocked,set())

    def test_manual_block_is_not_overridden_by_timed_notice(self):
        self.c.refresh_rooms()
        self.c.update_block("block",{"room":305})
        self.c.notice("Rooms 305 and 401 must be empty and clean at 17:04 and stay that way for one hour.")
        self.api.hotel_time="18:05"
        self.c.release_notices()
        self.assertEqual(self.c.blocked,{"305"})

    def test_unknown_metadata_recovered_before_fallback(self):
        self.api.event("guest.arrived",booking_id="B1")
        self.sync()
        self.c.handle_arrivals()
        self.assertEqual(self.api.posts,[])
        self.api.bookings=[booking("B1","single",comment="Third floor")]
        self.api.hotel_time="09:12"
        self.c.refresh_bookings()
        self.c.handle_arrivals()
        self.assertEqual(self.api.posts[0][1]["room"]//100,3)

    def test_nested_booking_details_preserve_id(self):
        payload={"report":[{"booking_id":"B1","details":{"room_type":"family","step_free":False}}]}
        rows=hotel.booking_records(payload)
        self.assertTrue(any(r.get("booking_id")=="B1" and r.get("room_type")=="family" for r in rows))

    def test_unknown_accessibility_value_is_conservative(self):
        b={"booking_id":"B1","room_type":"double","step_free":""}
        self.c.refresh_rooms()
        self.assertEqual(self.c.choose_room(b)["floor"],1)

    def paginated_report(self, pages, start=1, fail_once=None):
        calls=[]
        self.requested_pages=calls
        real_get=self.api.get
        failures=set(fail_once or ())
        def get(path):
            if path.startswith("/bookings"):
                page=int(path.split("=")[1]) if "=" in path else start
                calls.append(page)
                if page in failures:
                    failures.remove(page)
                    raise hotel.APIError(503,"temporary")
                return {"bookings":pages[page-start],"page":page,"pages":len(pages),"report_time":"09:00","hotel_time":self.api.hotel_time}
            return real_get(path)
        self.api.get=get

    def test_paginated_preexisting_bookings_all_recovered(self):
        # Mirrors the live eight-record page size and missing arrivals.
        first=[booking("B"+str(i)) for i in range(100,108)]
        arrivals=[booking("B4242","single"),booking("B4228","double",step_free=True),
                  booking("B4227","family"),booking("B4251","double"),
                  booking("B4236","single",comment="Third floor")]
        self.paginated_report([first,arrivals[:3],arrivals[3:]])
        for b in arrivals: self.api.event("guest.arrived",booking_id=b["booking_id"])
        self.sync()
        self.c.handle_arrivals()
        assignments={v["booking_id"]:v["room"] for p,v in self.api.posts if p=="/assign"}
        self.assertEqual(set(assignments),{b["booking_id"] for b in arrivals})
        self.assertEqual(assignments["B4228"]//100,1)
        self.assertEqual(assignments["B4227"]%100,5)
        self.assertEqual(assignments["B4236"]//100,3)
        self.assertEqual(self.requested_pages,[1,2,3])
        self.c.refresh_bookings()
        self.assertEqual(self.requested_pages,[1,2,3,1])

    def test_pagination_retries_failed_page_without_refetching_successful_page(self):
        self.paginated_report([[booking("B1")],[booking("B2")],[booking("B3")]],fail_once={2})
        self.c.refresh_bookings()
        self.assertNotIn("B2",self.c.bookings)
        self.assertIn("B3",self.c.bookings)
        self.assertTrue(self.c.force_report)
        self.c.refresh_bookings()
        self.assertIn("B2",self.c.bookings)
        self.assertFalse(self.c.force_report)
        self.assertEqual(self.requested_pages,[1,2,3,1,2])

    def test_zero_based_pagination(self):
        self.paginated_report([[booking("B1")],[booking("B2")]],start=0)
        self.c.refresh_bookings()
        self.assertEqual(self.requested_pages,[0,1])
        self.assertEqual(set(self.c.bookings),{"B1","B2"})

    def test_ignored_page_parameter_cannot_be_marked_complete(self):
        def get(path):
            return {"bookings":[booking("B1")],"page":1,"pages":3,"report_time":"09:00"}
        self.api.get=get
        self.c.refresh_bookings()
        self.assertTrue(self.c.force_report)
        self.assertEqual(set(self.c.report_pages),{1})

    def test_snapshot_change_reloads_all_pages(self):
        generation=["09:00"]
        calls=[]
        def get(path):
            page=int(path.split("=")[1]) if "=" in path else 1
            calls.append((generation[0],page))
            return {"bookings":[booking("B"+generation[0]+str(page))],"page":page,"pages":2,"report_time":generation[0]}
        self.api.get=get
        self.c.refresh_bookings()
        generation[0]="10:00"
        self.c.refresh_bookings()
        self.assertEqual(calls,[("09:00",1),("09:00",2),("10:00",1),("10:00",2)])
        self.assertIn("B10:002",self.c.bookings)

    def test_cross_snapshot_page_not_accepted(self):
        def get(path):
            page=int(path.split("=")[1]) if "=" in path else 1
            return {"bookings":[booking("B"+str(page))],"page":page,"pages":2,"report_time":"09:00" if page==1 else "10:00"}
        self.api.get=get
        self.c.refresh_bookings()
        self.assertNotIn("B2",self.c.bookings)
        self.assertTrue(self.c.force_report)

    def test_capacity_and_accessibility(self):
        b=booking("B1","double",step_free=True)
        self.assertFalse(hotel.suitable(b,room(101),set()))
        self.assertFalse(hotel.suitable(b,room(203),set()))
        self.assertTrue(hotel.suitable(b,room(105),set()))
        self.assertFalse(hotel.suitable(b,room(103,clean=False),set()))
        self.assertFalse(hotel.suitable(b,room(103,occupied="X"),set()))
    def test_comment_preference(self):
        b=booking("B1",comment="Please put me on the third floor.")
        self.c.refresh_rooms()
        self.assertEqual(self.c.choose_room(b)["floor"],3)
    def test_top_floor(self):
        b=booking("B1",comment="Prefer a high floor, please.")
        self.c.refresh_rooms()
        self.assertEqual(self.c.choose_room(b)["floor"],4)
    def test_exact_room(self):
        self.c.refresh_rooms()
        self.assertEqual(self.c.choose_room(booking("B1",comment="Please give me room 302"))["room"],302)
    def test_reserves_accessible_rooms(self):
        self.c.refresh_rooms()
        chosen=self.c.choose_room(booking("B1"))
        self.assertNotEqual(chosen["floor"],1)
    def test_arrival_stale_booking_event(self):
        self.api.bookings=[booking("B1","single")]
        self.api.event("booking.changed",booking_id="B1",changes={"room_type":"double","step_free":True})
        self.api.event("guest.arrived",booking_id="B1")
        self.sync()
        self.c.handle_arrivals()
        self.assertEqual(self.api.posts[0][0],"/assign")
        self.assertIn(self.api.posts[0][1]["room"],[103,104,105])
        self.c.handle_arrivals()
        self.assertEqual(len(self.api.posts),1)
    def test_cancellation(self):
        self.api.bookings=[booking("B1")]
        self.api.event("guest.arrived",booking_id="B1")
        self.api.event("booking.cancelled",booking_id="B1")
        self.sync()
        self.c.handle_arrivals()
        self.assertEqual(self.api.posts,[])
    def test_cleaners(self):
        self.api.rooms=[room(101,False),room(102,False),room(103,False),room(104,False,"B1")]
        self.sync()
        self.c.handle_cleaning()
        self.c.handle_cleaning()
        self.assertEqual(len(self.api.posts),2)
        self.assertNotIn(104,[p[1]["room"] for p in self.api.posts])
    def test_multitopic_safety(self):
        topics=hotel.classify("Water is coming through the ceiling, I want a refund!")
        self.assertTrue({"safety","room_problem","refund"}<=set(topics))
        self.assertTrue(hotel.needs_repair("Water is leaking through the ceiling",topics))
        self.assertNotIn("refund",hotel.classify("My TV is broken"))
    def test_routine_topics(self):
        examples=[
            ("The neighbours are playing loud music","noise"),
            ("Can I check in early?","early_checkin"),
            ("My train is delayed; I will arrive late","late_arrival"),
            ("I forgot my wallet","lost_property"),
            ("What time is breakfast?","question"),
            ("The shower is not working","room_problem"),
        ]
        for text,topic in examples:
            with self.subTest(text=text):
                labels=hotel.classify(text)
                self.assertIn(topic,labels)
                self.assertNotIn("safety",labels)
    def test_reply_and_repair_once(self):
        self.api.bookings=[booking("B1")]
        self.api.rooms[0]["occupied_by"]="B1"
        self.api.event("message.received",message_id="M1",booking_id="B1",text="The toilet is broken")
        self.api.event("message.received",message_id="M2",booking_id="B1",text="I want a refund")
        self.sync()
        self.c.handle_messages()
        self.c.handle_repairs()
        self.c.handle_messages()
        self.c.handle_repairs()
        replies=[p[1] for p in self.api.posts if p[0]=="/reply"]
        self.assertEqual(len(replies),2)
        self.assertFalse(replies[0]["escalate"])
        self.assertTrue(replies[1]["escalate"])
        self.assertIn("only the manager",replies[1]["text"])
        self.assertEqual(sum(p[0]=="/repair" for p in self.api.posts),1)
    def test_notice_evacuate(self):
        self.api.bookings=[booking("B1","double")]
        self.api.rooms[12]["occupied_by"]="B1"
        self.api.event("notice",text="Floor 3 must be evacuated by 10:00.")
        self.sync()
        self.c.handle_evacuations()
        self.assertTrue("303" in self.c.blocked)
        self.assertEqual(self.api.posts[0][0],"/assign")
        self.assertNotEqual(self.api.posts[0][1]["room"]//100,3)
    def test_checkpoint_resume(self):
        self.api.bookings=[booking("B1")]
        self.api.event("guest.arrived",booking_id="B1")
        self.sync()
        self.c.handle_arrivals()
        self.c.save_checkpoint()
        resumed=hotel.Controller(self.api)
        resumed.load_checkpoint()
        resumed.fetch_events()
        resumed.refresh_rooms()
        resumed.handle_arrivals()
        self.assertEqual(sum(p[0]=="/assign" for p in self.api.posts),1)
    def test_event_pagination(self):
        for i in range(105):
            self.api.event("guest.arrived",booking_id=f"B{i}")
        self.c.fetch_events()
        self.assertEqual(self.c.cursor,105)
        self.assertEqual(len(self.c.arrivals),105)


if __name__=="__main__":
    unittest.main()
