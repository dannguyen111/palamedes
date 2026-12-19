import logging

from django.shortcuts import render, redirect, get_object_or_404
import stripe
from decimal import Decimal
from django.conf import settings
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.db import transaction
from django.db.models import Sum, Q
from django.db.models.functions import Coalesce
from .models import HousePoint, Due, Task, Announcement, ProcessedStripeSession
from .forms import NMPointRequestForm, ActivePointRequestForm, DirectPointAssignmentForm, SingleDueForm, BulkDueForm, BulkPointForm
from users.models import CustomUser
from django.http import Http404, HttpResponse, JsonResponse

logger = logging.getLogger(__name__)

@login_required
def dashboard(request):
    user = request.user
    
    # Calculate Total Approved Points
    points_data = HousePoint.objects.filter(user=user, status='APPROVED').aggregate(Sum('amount'))
    total_points = points_data['amount__sum'] or 0 

    pending_data = HousePoint.objects.filter(user=user, status='PENDING').aggregate(Sum('amount'))
    pending_points = pending_data['amount__sum'] or 0
    
    # Calculate Total Dues Owed
    dues_data = Due.objects.filter(assigned_to=user, is_paid=False).aggregate(Sum('amount'))
    dues_balance = dues_data['amount__sum'] or 0.00
    
    # Count Pending Tasks
    pending_tasks_count = Task.objects.filter(assigned_to=user, completed=False).count()
    
    # Get Chapter Announcements (Recent 5)
    if user.chapter:
        announcements = Announcement.objects.filter(chapter=user.chapter).order_by('-date_posted')[:5]
    else:
        announcements = []

    context = {
        'total_points': total_points,
        'pending_points': pending_points,
        'dues_balance': dues_balance,
        'pending_tasks_count': pending_tasks_count,
        'announcements': announcements
    }
    
    return render(request, 'dashboard/dashboard.html', context)

@login_required
def submit_points(request):
    user = request.user
    
    # Determine which form to use based on Status
    if user.status == 'NM':
        FormClass = NMPointRequestForm
    else:
        FormClass = ActivePointRequestForm

    if request.method == 'POST':
        # We pass 'user' to the form init so it can filter the dropdowns
        form = FormClass(user, request.POST) if user.status == 'NM' else FormClass(request.POST)
        
        if form.is_valid():
            point_req = form.save(commit=False)
            point_req.user = user             # The points are for me
            point_req.submitted_by = user     # I submitted it
            point_req.chapter = user.chapter  # Link to chapter
            
            # If Active, no specific approver is set (whoever has the permission will handle)
            # If NM, the form already handled setting 'assigned_approver'
            
            point_req.save()
            messages.success(request, 'Point request submitted successfully!')
            return redirect('dashboard')
    else:
        form = FormClass(user) if user.status == 'NM' else FormClass()

    return render(request, 'dashboard/submit_points.html', {'form': form})

# View for Actives to give points to NMs directly
@login_required
def assign_points(request):
    has_permission = (request.user.status != 'NM') or (request.user.position and request.user.position.can_manage_points)

    if not has_permission:
        messages.error(request, "You do not have permission to do that.")
        return redirect('dashboard')

    if request.method == 'POST':
        form = DirectPointAssignmentForm(request.user, request.POST)
        if form.is_valid():
            point = form.save(commit=False)
            point.submitted_by = request.user
            point.assigned_approver = request.user
            point.chapter = request.user.chapter
            point.status = 'APPROVED' # Auto-approve!
            point.save()
            messages.success(request, f"Points assigned to {point.user.username}!")
            return redirect('dashboard')
    else:
        form = DirectPointAssignmentForm(request.user)
    
    return render(request, 'dashboard/assign_points.html', {'form': form})

@login_required
def manage_point_request(request, pk):
    # Users without a chapter are turned away first: filtering on
    # chapter_id=None would match points that also have no chapter.
    if request.user.chapter_id is None:
        messages.error(request, "You do not have permission to manage this request.")
        return redirect('points_hub')
    point = get_object_or_404(HousePoint, pk=pk, chapter_id=request.user.chapter_id)

    # Security: Ensure user is allowed to modify this.
    # No one approves points for themselves, except when accepting a
    # counter-offer on their own request (is_owner_countering).
    is_own_points = point.user == request.user
    is_approver = point.assigned_approver == request.user and not is_own_points
    is_top2 = (
        bool(request.user.position and request.user.position.can_manage_points)
        and point.assigned_approver is None
        and not is_own_points
    )
    is_owner_countering = point.submitted_by == request.user and point.status == 'COUNTERED'

    if not (is_approver or is_top2 or is_owner_countering):
        messages.error(request, "You do not have permission to manage this request.")
        return redirect('points_hub')

    if request.method == 'POST':
        action = request.POST.get('action')
        feedback = request.POST.get('feedback', '')

        if action == 'approve':
            point.status = 'APPROVED'
            point.feedback = feedback
            if point.submitted_by == request.user:
                pass
            else:
                point.assigned_approver = request.user
            point.save()
            messages.success(request, f"Request approved for {point.amount} points.")

        elif action == 'reject':
            point.status = 'REJECTED'
            point.feedback = feedback
            point.assigned_approver = request.user
            point.save()
            messages.warning(request, "Request rejected.")

        elif action == 'counter':
            try:
                new_amount = int(request.POST.get('new_amount'))
                point.amount = new_amount
                point.feedback = feedback
                
                # SWAP LOGIC: If I am the Approver, send it back to Submitter
                if point.status == 'PENDING':
                    point.status = 'COUNTERED'
                    point.assigned_approver = request.user
                
                # If I am the Submitter (accepting a counter but changing value), send back to Approver
                elif point.status == 'COUNTERED':
                    point.status = 'PENDING'
                
                point.save()
                messages.info(request, f"Counter-offer sent: {new_amount} points.")
            except ValueError:
                messages.error(request, "Invalid amount for counter-offer.")

    return redirect('points_hub')

@login_required
def points_hub(request):
    user = request.user
    chapter = user.chapter

    # Summary Stats
    total_points = user.points_received.filter(status='APPROVED').aggregate(Sum('amount'))['amount__sum'] or 0

    # Inbox Logic
    my_action_items = HousePoint.objects.filter(
        chapter=chapter
    ).filter(
        Q(assigned_approver=user, status='PENDING') | 
        Q(submitted_by=user, status='COUNTERED')
    ).order_by('-date_submitted')

    exec_queue = []
    if user.position and user.position.can_manage_points:
        exec_queue = HousePoint.objects.filter(
            chapter=chapter,
            assigned_approver__isnull=True,
            status='PENDING'
        ).exclude(submitted_by=user)

    # Leaderboards
    leaderboard_data = CustomUser.objects.filter(chapter=chapter).annotate(
        total_points_val=Coalesce(
            Sum('points_received__amount', filter=Q(points_received__status='APPROVED')),
            0
        )
    ).order_by('-total_points_val')

    active_leaderboard = [u for u in leaderboard_data if u.status != 'NM']
    nm_leaderboard = [u for u in leaderboard_data if u.status == 'NM']

    # MOTHER LOGS (Split & Filtered)
    
    # Base Query
    base_logs = HousePoint.objects.filter(chapter=chapter)
    
    # Dropdown Data
    all_members = CustomUser.objects.filter(chapter=chapter).order_by('first_name')
    approvers_list = all_members.exclude(status='NM') 

    # A. Apply Filters to Base Query
    recipient_id = request.GET.get('recipient', '')
    if recipient_id and recipient_id.isdigit():
        base_logs = base_logs.filter(user_id=recipient_id)
        
    approver_id = request.GET.get('approver', '')
    if approver_id and approver_id.isdigit():
        base_logs = base_logs.filter(assigned_approver_id=approver_id)

    # B. Apply Sorting
    sort_param = request.GET.get('sort', '-date_submitted') 
    if sort_param in ['amount', '-amount', 'date_submitted', '-date_submitted']:
        base_logs = base_logs.order_by(sort_param)
    else:
        base_logs = base_logs.order_by('-date_submitted')

    # C. Split into Two Separate Lists
    nm_logs = base_logs.filter(user__status='NM')[:50]
    active_logs = base_logs.exclude(user__status='NM')[:50]

    # Who may edit a logged amount, and how many items are waiting on this
    # user. Both are derived, and the template can't express them without
    # contorting itself, so they are computed here.
    can_manage_points = bool(user.position and user.position.can_manage_points)
    can_manage_nm_points = bool(user.position and user.position.can_manage_nm_points)

    context = {
        'total_points': total_points,
        'my_action_items': my_action_items,
        'exec_queue': exec_queue,
        'queue_count': len(my_action_items) + len(exec_queue),
        'can_edit_nm': can_manage_points or can_manage_nm_points,
        'can_edit_act': can_manage_points,
        'active_leaderboard': active_leaderboard,
        'nm_leaderboard': nm_leaderboard,
        
        'nm_logs': nm_logs,
        'active_logs': active_logs,
        
        'chapter_members': all_members,
        'approvers_list': approvers_list,
        'current_recipient': int(recipient_id) if recipient_id.isdigit() else None,
        'current_approver': int(approver_id) if approver_id.isdigit() else None,
        'current_sort': sort_param
    }
    
    return render(request, 'dashboard/points_hub.html', context)

@login_required
def dues_dashboard(request):
    user = request.user
    
    # Security: Only People with Managing dues permission can see Treasurer View
    is_treasurer = bool(user.position and user.position.can_manage_finance)
    
    # My Personal Bill
    my_dues = Due.objects.filter(assigned_to=user, is_paid=False).order_by('due_date')
    my_history = Due.objects.filter(assigned_to=user, is_paid=True).order_by('-due_date')

    total_due = my_dues.aggregate(Sum('amount'))['amount__sum'] or 0
    
    context = {
        'my_dues': my_dues,
        'my_history': my_history,
        'is_treasurer': is_treasurer,
        'total_due': total_due
    }
    return render(request, 'dashboard/dues_dashboard.html', context)

def _helper_single_transaction(request, single_form):
    if single_form.is_valid():
        saved_due = single_form.save()
        messages.success(request, f'Charge was assigned to {saved_due.assigned_to} successfully.')
        return redirect('dues_dashboard')
    return None

def _helper_bulk_transaction(request, bulk_form):
    if bulk_form.is_valid():
        data = bulk_form.cleaned_data
        target_group = data['target_group'] 
        users_to_charge = []
        members = CustomUser.objects.filter(chapter = request.user.chapter)

        if target_group == 'ALL':
            users_to_charge = members
        elif target_group == 'ACTIVES':
            users_to_charge = members.exclude(status = 'NM')
        elif target_group == 'NMS':
            users_to_charge = members.filter(status = 'NM')
        elif target_group == 'PLEDGE_CLASS':
            sem, year = members.get('pledge_semester'), members.get('pledge_year')

            if sem and year:
                users_to_charge = members.filer(pledge_semester = sem, pledge_year = year)
        elif target_group == 'SELECTED':
            id_string = data.get('selected_user_ids', '')
            if id_string:
                id_list = id_string.split(',')
                users_to_charge = members.filter(id__in=id_list)

        count = 0 
        for u in users_to_charge:
            Due.objects.create(
                title=data['title'],
                amount=data['amount'],
                due_date=data['due_date'],
                assigned_to=u
            )
            count += 1

        messages.success(request, f'Bulk charge assigned to {count} members.')
        return redirect('dues_dashboard')
    return None

@login_required
def manage_dues_creation(request):
    # Security Check
    if not (request.user.position and request.user.position.can_manage_finance):
        messages.error(request, "Access Denied.")
        return redirect('dues_dashboard')

    single_form = SingleDueForm(request.user)
    bulk_form = BulkDueForm()
    # The tabs are links, so a GET picks the starting tab. POST handling
    # below still overrides it (a bulk submit must come back on 'bulk').
    active_tab = 'bulk' if request.GET.get('tab') == 'bulk' else 'single'
    if request.method == 'POST':
        single_form = SingleDueForm(request.user, request.POST)
        if 'submit_single' in request.POST:
            result = _helper_single_transaction(request, single_form)

            if result:
                return result
    
    # Handle "Pre-fill" from Directory Selection
    initial_data = {}
    if request.method == 'POST' and 'directory_selection' in request.POST:
        active_tab = 'bulk'
        # Get list of IDs from the directory checkboxes
        selected_ids = request.POST.getlist('selected_members')
        if selected_ids:
            initial_data = {
                'target_group': 'SELECTED',
                'selected_user_ids': ','.join(selected_ids)
            }
            messages.info(request, f"Selected {len(selected_ids)} members for billing.")
    
    bulk_form = BulkDueForm(initial=initial_data)

    # Handle Form Submission (Creating the Dues)
    if request.method == 'POST' and 'submit_bulk' in request.POST:
        bulk_form = BulkDueForm(request.POST)
        active_tab = 'bulk'
        result = _helper_bulk_transaction(request, bulk_form)

        if result:
            return result

    context = {
        'single_form': single_form,
        'bulk_form': bulk_form,
        'active_tab': active_tab
    }
    return render(request, 'dashboard/manage_dues.html', context)

stripe.api_key = settings.STRIPE_SECRET_KEY

@login_required
def payment_page(request, pk):
    due = get_object_or_404(Due, pk = pk, assigned_to = request.user)

    context = {
        'due' : due,
    }

    return render(request, 'dashboard/payment_page.html', context)

@login_required
def create_bulk_checkout_session(request):
    if request.POST:
        ids = request.POST.getlist('due_ids')

        dues = Due.objects.filter(pk__in = ids, assigned_to = request.user)

        stripe_line_items = []
        valid_due_ids = []

        for due in dues:
            temp = {
                        'price_data' : {
                            'currency' : 'usd',
                            'product_data' : {
                                'name' : due.title
                            },
                            'unit_amount_decimal' : due.amount * 100
                        }, 
                        'quantity' : 1,
                    }

            stripe_line_items.append(temp)
            valid_due_ids.append(str(due.id))

        try:
            bulk_checkout = stripe.checkout.Session.create(
                line_items = stripe_line_items,
                mode = 'payment',
                metadata = {
                    'user_id' : request.user.id,
                    'payment_type': 'bulk_payment',
                    'due_ids_str': ",".join(valid_due_ids)
                },
                success_url=request.build_absolute_uri(reverse('payment_success')) + '?session_id={CHECKOUT_SESSION_ID}',
                cancel_url=request.build_absolute_uri(reverse('dashboard')),
            )
            return redirect(bulk_checkout.url, code = 303)

        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)

    return redirect('dashboard')



@login_required
def process_payment(request, pk):
    if request.POST:
        due = get_object_or_404(Due, pk = pk, assigned_to = request.user)

        amount_str = request.POST.get('due_amount') 
        amount = int(float(amount_str) * 100)
        title = due.title

        try:
            checkout_session = stripe.checkout.Session.create(
                line_items=[
                    {
                        'price_data' : {
                            'currency' : 'usd',
                            'product_data' : {
                                'name' : title
                            },
                            'unit_amount_decimal' : amount
                        }, 
                        'quantity' : 1,
                    }
                ],

                mode='payment',
                metadata={
                    'due_id': due.pk,      
                    'user_id': request.user.id,
                    'payment_type': 'single'
                },
                success_url=request.build_absolute_uri(reverse('payment_success')) + '?session_id={CHECKOUT_SESSION_ID}',
                cancel_url=request.build_absolute_uri(reverse('payment_page', args=[pk])),

            )

            return redirect(checkout_session.url, code = 303)

        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)

    return redirect('dashboard')

def apply_paid_session(session, metadata, user):
    """Apply a paid Checkout Session to the dues it was for, once.

    Both the success page and the Stripe webhook call this, in either order
    and possibly at the same time. Returns the receipt page's context.
    """
    amount_paid = Decimal(session.amount_total) / Decimal(100)

    with transaction.atomic():
        # session_id is unique, so only the first call applies the payment.
        # Any later one just gets the receipt.
        _, first_time = ProcessedStripeSession.objects.get_or_create(
            session_id=session.id,
            defaults={'user': user, 'amount': amount_paid},
        )

        if metadata.get('payment_type') == 'bulk_payment':
            due_ids = [i for i in metadata.get('due_ids_str', '').split(',') if i.isdigit()]
            dues_paid = list(
                Due.objects.select_for_update().filter(pk__in=due_ids, assigned_to=user)
            )
            if first_time:
                for due in dues_paid:
                    # Keep the amount so history shows what was paid.
                    due.is_paid = True
                    due.save(update_fields=['is_paid'])
            return {'dues': dues_paid}

        due = get_object_or_404(
            Due.objects.select_for_update(),
            pk=metadata.get('due_id'),
            assigned_to=user,
        )
        if first_time:
            due.amount -= amount_paid
            if due.amount <= 0:
                due.is_paid = True
            due.save()

    return {'due': due, 'amount_paid': amount_paid}

@csrf_exempt
@require_POST
def stripe_webhook(request):
    """Stripe calls this when a checkout is paid, so the payment is recorded
    even if the member never comes back to the success page."""
    if not settings.STRIPE_WEBHOOK_SECRET:
        # Without the secret anyone could fake a payment, so accept nothing.
        logger.error("Stripe webhook called but STRIPE_WEBHOOK_SECRET is not set.")
        return HttpResponse(status=503)

    try:
        event = stripe.Webhook.construct_event(
            request.body,
            request.headers.get('Stripe-Signature', ''),
            settings.STRIPE_WEBHOOK_SECRET,
        )
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponse(status=400)

    # Some payment methods finish later. Those arrive as "completed" but
    # unpaid, then as "async_payment_succeeded" once the money is in.
    if event.type not in ('checkout.session.completed', 'checkout.session.async_payment_succeeded'):
        return HttpResponse(status=200)

    session = event.data.object
    metadata = session.metadata.to_dict() if session.metadata else {}
    if session.payment_status != 'paid' or metadata.get('payment_type') not in ('single', 'bulk_payment'):
        return HttpResponse(status=200)

    # Asking Stripe to retry won't bring back a deleted member or charge, so
    # these are logged for someone to look at.
    user = CustomUser.objects.filter(pk=metadata.get('user_id')).first()
    if user is None:
        logger.error("Stripe session %s was paid by a member who no longer exists.", session.id)
        return HttpResponse(status=200)
    try:
        context = apply_paid_session(session, metadata, user)
    except Http404:
        context = {}
    if not (context.get('due') or context.get('dues')):
        logger.error("Stripe session %s was paid but its charge no longer exists.", session.id)
    return HttpResponse(status=200)

@login_required
def payment_success(request):
    session_id = request.GET.get('session_id')
    if not session_id:
        messages.error(request, "Missing payment session information. Please try again.")
        return redirect('dashboard')

    try:
        session = stripe.checkout.Session.retrieve(session_id)
    except Exception:
        messages.error(request, "There was a problem verifying your payment. Please contact support if this persists.")
        return redirect('dashboard')

    # Only continue if Stripe says the money arrived. A session exists as
    # soon as checkout starts, even if the member cancels or is declined.
    if session.payment_status != 'paid':
        messages.error(request, "That payment didn't go through, so nothing was charged.")
        return redirect('dues_dashboard')

    # Only the member who started the checkout can use the link.
    # Stripe's metadata object has no .get(), so turn it into a plain dict.
    metadata = session.metadata.to_dict() if session.metadata else {}
    if str(metadata.get('user_id')) != str(request.user.id):
        messages.error(request, "This payment belongs to a different account.")
        return redirect('dashboard')

    context = apply_paid_session(session, metadata, request.user)
    return render(request, 'dashboard/successful_payment.html', context)

@login_required
def make_payment_treasurer(request, pk):
    if not (request.user.position and request.user.position.can_manage_finance):
        messages.error(request, "Access Denied.")
        return redirect('dues_dashboard')

    # Only dues belonging to members of the treasurer's own chapter.
    due = get_object_or_404(
        Due,
        pk=pk,
        assigned_to__isnull=False,
        assigned_to__chapter_id=request.user.chapter_id,
    )
    context = {
        'due' : due
    }

    return render(request, 'dashboard/paid_treasurer.html', context)

@login_required
@require_POST
def mark_paid(request, pk):
    if not (request.user.position and request.user.position.can_manage_finance):
        messages.error(request, "Only people with permission can verify payments.")
        return redirect('dues_dashboard')

    # Only dues belonging to members of the treasurer's own chapter.
    due = get_object_or_404(
        Due,
        pk=pk,
        assigned_to__isnull=False,
        assigned_to__chapter_id=request.user.chapter_id,
    )

    amount = request.POST.get('amount')
    if not amount:
        payment_amount = due.amount
    else:
        try:
            payment_amount = int(amount)
        except (TypeError, ValueError):
            messages.error(request, "Invalid payment amount. Please enter a whole number.")
            return redirect('brothers_due', due.assigned_to.pk)
        if payment_amount < 0:
            messages.error(request, "Invalid payment amount. Amount cannot be negative.")
            return redirect('brothers_due', due.assigned_to.pk)

    due.amount -= payment_amount

    if due.amount <= 0:
        due.is_paid = True
    due.save()

    if due.amount <= 0:
        messages.success(request, "Marked as Paid.")
    else:
        messages.success(request, f'The due has been updated. {due.assigned_to.first_name }  {due.assigned_to.last_name } still has {due.amount} left to pay.')

    return redirect('brothers_due', due.assigned_to.pk)

@login_required
def directory(request):
    user = request.user
    chapter = request.user.chapter
    members = CustomUser.objects.filter(chapter=chapter).order_by('status', 'last_name', 'first_name')

    query = request.GET.get('q')
    if query:
        members = members.filter(
            Q(first_name__icontains=query) | 
            Q(last_name__icontains=query) |
            Q(major__icontains=query) |
            Q(hometown__icontains=query)
        )

    status_filter = request.GET.get('status')
    if status_filter:
        members = members.filter(status=status_filter)
    
    context = {
        'members': members,
        'search_query': query or ""
    }
    return render(request, 'dashboard/directory.html', context)

@login_required
def unpaid_directory(request):
    if not (request.user.position and request.user.position.can_manage_finance):
        messages.error(request, "Access Denied.")
        return redirect('dues_dashboard')

    chapter = request.user.chapter
    members = CustomUser.objects.filter(dues__is_paid = False, chapter = chapter).distinct() \
        .annotate(total_dues=Sum('dues__amount')
    )

    member_filter = request.GET.get('filter')
    if member_filter:
        members = members.filter(
            Q(first_name__icontains = member_filter) |
            Q(last_name__icontains = member_filter) |
            Q(major__icontains = member_filter) |
            Q(hometown__icontains = member_filter)
    )

    status_filter = request.GET.get('status')
    if status_filter:
        members = members.filter(status=status_filter)

    context = {
        'members' : members, 
        'search_query' : member_filter or ""
    }

    return render(request, 'dashboard/unpaid_directory.html', context)

@login_required
def dues_member(request, pk):
    # Treasurer drill-down from "Who still owes". Members see their own dues
    # on the dues dashboard.
    if not (request.user.position and request.user.position.can_manage_finance):
        messages.error(request, "Access Denied.")
        return redirect('dues_dashboard')

    brother = get_object_or_404(CustomUser, pk=pk, chapter_id=request.user.chapter_id)
    dues = Due.objects.filter(assigned_to=brother).order_by('is_paid', 'due_date')

    context = {
        'brother' : brother, 
        'dues' : dues
    }

    return render(request, 'dashboard/member_dues_details.html', context)



@login_required
def brother_profile(request, pk):
    # Fetch the specific brother or show 404
    brother = get_object_or_404(CustomUser, pk=pk)
    
    # Only allow viewing members of the SAME chapter
    if brother.chapter != request.user.chapter:
        messages.error(request, "You cannot view profiles from other chapters.")
        return redirect('dashboard')

    context = {
        'brother': brother
    }
    return render(request, 'dashboard/brother_profile.html', context)

@login_required
def manage_points_creation(request):
    # Check Permission
    if not (request.user.position and request.user.position.can_manage_points):
        messages.error(request, "Access Denied.")
        return redirect('dashboard')

    # Handle "Handoff" from Directory
    initial_data = {}
    if request.method == 'POST' and 'directory_selection' in request.POST:
        selected_ids = request.POST.getlist('selected_members')
        if selected_ids:
            initial_data = {
                'target_group': 'SELECTED',
                'selected_user_ids': ','.join(selected_ids)
            }
            messages.info(request, f"Selected {len(selected_ids)} members for point assignment.")
    
    form = BulkPointForm(initial=initial_data)

    # Handle Submission
    if request.method == 'POST' and 'submit_bulk_points' in request.POST:
        form = BulkPointForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            
            # Find Users (Reusing logic from Dues)
            target = data['target_group']
            base_qs = CustomUser.objects.filter(chapter=request.user.chapter)
            users_to_update = []

            if target == 'ALL': users_to_update = base_qs
            elif target == 'ACTIVES': users_to_update = base_qs.exclude(status='NM')
            elif target == 'NMS': users_to_update = base_qs.filter(status='NM')
            elif target == 'PLEDGE_CLASS':
                if data['pledge_semester'] and data['pledge_year']:
                    users_to_update = base_qs.filter(pledge_semester=data['pledge_semester'], pledge_year=data['pledge_year'])
            elif target == 'SELECTED':
                id_string = data.get('selected_user_ids', '')
                if id_string:
                    users_to_update = base_qs.filter(id__in=id_string.split(','))

            # Execute
            count = 0
            for u in users_to_update:
                HousePoint.objects.create(
                    user=u,
                    submitted_by=request.user,
                    chapter=request.user.chapter,
                    amount=data['amount'],
                    description=data['description'],
                    date_for=data['date_for'],
                    status='APPROVED', # Admin actions are auto-approved
                    assigned_approver=request.user 
                )
                count += 1
            
            messages.success(request, f"Successfully processed points for {count} members.")
            return redirect('dashboard')

    return render(request, 'dashboard/manage_points.html', {'form': form})

@login_required
def edit_log_point(request, pk):
    if request.user.chapter_id is None:
        messages.error(request, "You do not have permission to edit this log.")
        return redirect('points_hub')
    point = get_object_or_404(HousePoint, pk=pk, chapter_id=request.user.chapter_id)

    if point.user == request.user:
        messages.error(request, "You can't edit your own point log.")
        return redirect('points_hub')

    # Check permissions
    can_edit_all = request.user.position and request.user.position.can_manage_points
    can_edit_nm = request.user.position and request.user.position.can_manage_nm_points and point.user.status == 'NM'
    
    if not (can_edit_all or can_edit_nm):
        messages.error(request, "You do not have permission to edit this log.")
        return redirect('points_hub')

    if request.method == 'POST':
        try:
            new_amount = int(request.POST.get('amount'))
            point.amount = new_amount
            point.save()
            messages.success(request, f"Point transaction for {point.user.first_name} updated successfully.")
        except ValueError:
            messages.error(request, "Invalid amount provided.")
            
    return redirect('points_hub')