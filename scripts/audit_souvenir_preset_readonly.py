"""Owner-requested bounded read-only review of won tenders / existing index."""
import json, os
from collections import Counter
from django.db import connection, transaction
from django.utils import timezone
from tender_selection.models import Tender
def emit(key,value): print(key,json.dumps(value,default=str,ensure_ascii=False),flush=True)
def main():
    with transaction.atomic():
        with connection.cursor() as c:
            c.execute("SET TRANSACTION READ ONLY")
        if os.environ["AUDIT_ENV"]=="prod":
            from tenders.models import TenderSourceItem,TenderCommercialItem,TenderEstimate,TenderLine
            won=Tender.objects.filter(outcome_status="won")
            emit("WON_COUNT",won.count())
            for t in won.order_by("-outcome_checked_at","-pk")[:2]:
                src=list(TenderSourceItem.objects.filter(tender=t,is_active=True).values("original_text","quantity","unit")[:150])
                items=list(TenderCommercialItem.objects.filter(tender=t,status="active").values("display_name","quantity","unit")[:150])
                est=TenderEstimate.objects.filter(tender=t).order_by("-updated_at").first()
                lines=list(TenderLine.objects.filter(estimate=est).values("name","quantity")[:150]) if est else []
                emit("WON",{"number":t.purchase_number,"title":t.title,"object_info":t.object_info,"source_items":src,"commercial_items":items,"estimate_lines":lines})
            return
        from tender_selection.models import TenderHistory,EisIntakeSettings
        from tender_selection.eis_intake_rules import LocalFilter,default_rules
        from tender_selection.eis_intake_store import history_facts
        now=timezone.now()
        cfg=EisIntakeSettings.objects.filter(pk=1).first()
        emit("CURRENT_WORDS",{k:cfg.rules.get(k) for k in ("title_plus","title_minus","items_plus","items_minus")} if cfg else {})
        plus="сувенир, подарочн+набор, подарочн+комплект, промопродукц, брендирован, фирменн+символик, имиджев+продукц, рекламн+сувенир, продукц+логотип"
        items="термос, термокруж, шоппер, флеш, пауэрбанк, повербанк, ежедневник+логотип, блокнот+логотип, кружк+логотип, ручк+логотип, подарочн+набор, сувенир"
        minus="наградн+продукц, спортивн+наград, кубк+медал, медал+награжден, памятн+медал, государственн+наград, типографск+бланк, учебник, медицинск, лекарственн, продукт+питан, нефтепродукт, строительн+работ"
        variants={
          "compact":LocalFilter({**default_rules(),"title_plus":plus,"items_plus":items,"title_minus":minus}),
          "no_minus":LocalFilter({**default_rules(),"title_plus":plus,"items_plus":items}),
          "title_only":LocalFilter({**default_rules(),"title_plus":plus,"title_minus":minus})
        }
        counts=Counter(); rows={k:[] for k in variants}; rejected=[]; all_active=Counter()
        for h in TenderHistory.objects.filter(eis_observed_at__isnull=False).only("source","law","purchase_number","title","eis_index","okpd2","max_price","collecting_finished_at","published_at","region","purchase_type","customer_inn","source_url").iterator(chunk_size=300):
            f=history_facts(h); counts[(h.source,"total")]+=1
            if f["deadline"] and f["deadline"]>now: all_active[h.source]+=1
            for name,rule in variants.items():
                reason,hits=rule.decide(f,now)
                counts[(h.source,name,reason or "match")]+=1
                if not reason:
                    rows[name].append({"source":h.source,"number":h.purchase_number,"title":h.title,"price":h.max_price,"deadline":f["deadline"],"items":f["item_names"][:25],"n_items":len(f["item_names"]),"hits":hits,"needs_details":f["needs_details"]})
                elif name=="compact" and reason=="minus_words" and (hits["title_plus"] or hits["items_plus"]) and f["deadline"] and f["deadline"]>now:
                    rejected.append({"source":h.source,"title":h.title,"number":h.purchase_number,"items":f["item_names"][:12],"hits":hits})
        emit("COUNTS",{"|".join(k):v for k,v in counts.items()})
        emit("ACTIVE",dict(all_active))
        for name,data in rows.items():
            emit("MATCHES",{"variant":name,"total":len(data),"rows":sorted(data,key=lambda x:(-x["n_items"],x["title"]))[:45 if name=="compact" else 12]})
        emit("REJECTED",rejected[:25])
main()
