import logging
import csv
import re
from django import forms
from django.views.decorators.http import require_POST
from io import TextIOWrapper
from django.db.models import Q, Count, F, Prefetch, Sum
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth import logout
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.urls import reverse, reverse_lazy
from django.views.generic import ListView, CreateView, UpdateView, DeleteView, DetailView
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from datetime import datetime 
from django.core.exceptions import PermissionDenied
from .filters import FinancialRecordFilter, DuplicateRecordAttemptFilter, TransactionFilter, CreditFilter, ClientFilter
from django_filters.views import FilterView
from django.forms import inlineformset_factory
from .forms import flush_duplicate_attempts
from .forms import FinancialRecordForm, FinancialRecordUpdateForm, CSVUploadForm, BankForm, UserUpdateForm, TransactionForm, FinancialRecordFormSet, SellerForm, OrigenTransaccionForm, TransactionTypeForm, ClientForm, CreditForm, NoteUpdateForm, PaymentDocumentForm
from .models import FinancialRecord, Bank, DuplicateRecordAttempt, AccessRequest, Transaction, Seller, OrigenTransaccion, TransactionType, Client, PaymentDocument
from django.contrib.auth.views import LoginView
from django.contrib.auth.models import Group, User
from .decorators import group_required
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from .idempotency import (
    already_submitted, claim_submission, complete_submission,
    duplicate_response, DuplicateSubmission,
)
from .services import CSVProcessor 
from django.template.loader import render_to_string
from .forms import AccessRequestApprovalForm 
from .utils import calculate_effective_date, stream_csv, user_group_names
from . import alerts
from .correo import a_html
from .models import DuplicateAlertTemplate
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.templatetags.static import static
from .forms import BulkClientUploadForm
from django.utils import timezone
from django.db.models import Q
import json
from decimal import Decimal, InvalidOperation
import zoneinfo
from simple_history.models import DeletedObject


# Campos que cambian solos en cada guardado: no dicen nada en el historial.
HISTORY_NOISE_FIELDS = ('modificado', 'updated_at')
# Campos sin verbose_name en el modelo (ponérselo pediría una migración).
HISTORY_LABELS = {'linked_credit_note': 'Nota crédito vinculada', 'uploaded_by': 'Subido por'}
# Con qué estado nació el registro: un saldo a favor se crea ya «Aprobado» y nunca pasa
# por «Pendiente», así que sin esto su aprobación no aparecería en el historial.
HISTORY_INITIAL_FIELDS = ('payment_status', 'status')


def _history_label(meta, name):
    if name in HISTORY_LABELS:
        return HISTORY_LABELS[name]
    try:
        return meta.get_field(name).verbose_name
    except Exception:
        return name.replace('_', ' ')


def _history_value(value):
    if value is True:
        return 'Sí'
    if value is False:
        return 'No'
    if isinstance(value, DeletedObject):
        # simple-history también envuelve así la llave vacía (pk=None).
        return None if value.pk is None else '(eliminado)'
    return value


def history_with_deltas(obj):
    """
    Historial de `obj` (django-simple-history), del más reciente al más antiguo, con lo que
    cambió en cada paso: `h.delta` (el de simple-history) y `h.cambios`, la misma lista lista
    para pintar, con el nombre legible del campo y las llaves foráneas como objetos.

    Cada registro se compara con el siguiente de la lista ya cargada en vez de pedir
    `prev_record`, que lanza una consulta por fila.
    """
    records = list(obj.history.select_related('history_user'))
    meta = obj._meta
    for current, previous in zip(records, records[1:]):
        current.delta = current.diff_against(
            previous, excluded_fields=HISTORY_NOISE_FIELDS, foreign_keys_are_objs=True)
        current.cambios = []
        for change in current.delta.changes:
            current.cambios.append({
                'label': _history_label(meta, change.field),
                'old': _history_value(change.old),
                'new': _history_value(change.new),
            })
    for record in records:
        if record.history_type == '+':
            record.inicial = [
                {'label': _history_label(meta, name), 'value': getattr(record, name)}
                for name in HISTORY_INITIAL_FIELDS if getattr(record, name, None)
            ]
    return records

logger = logging.getLogger(__name__)



class CustomLoginView(LoginView):
    template_name = 'records/login.html'

    def get_success_url(self):
        if not self.request.user.groups.exists() and not self.request.user.is_superuser:
            AccessRequest.objects.get_or_create(user=self.request.user)
            return reverse_lazy('request_access')
        return reverse_lazy('record_list')

def logout_view(request):
    logout(request)
    return redirect('login')

@login_required
def request_access(request):
    return render(request, 'records/request_access.html')

@user_passes_test(lambda u: u.is_superuser)
def access_request_list(request):
    requests = AccessRequest.objects.filter(approved=False) 
    requests = requests.select_related('user').order_by('-timestamp')
    # Los roles se precargan: antes era una consulta por usuario.
    users = User.objects.prefetch_related('groups').order_by('-is_active', 'username')
    return render(request, 'records/access_request_list.html', {'requests': requests, 'users': users})

@user_passes_test(lambda u: u.is_superuser)
def approve_access_request(request, request_id):
    access_request = get_object_or_404(AccessRequest, id=request_id)
    access_request.approved = True
    access_request.save()
    
    access_request.user.is_active = True
    access_request.user.save()
    
    messages.success(request, f'Acceso aprobado para {access_request.user.username}.')
    return redirect('access_request_list')

@user_passes_test(lambda u: u.is_superuser)
def delete_access_request(request, request_id):
    access_request = get_object_or_404(AccessRequest, id=request_id)
    username = access_request.user.username

    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        try:
            access_request.delete()
            return JsonResponse({'success': True, 'message': f'Solicitud de acceso para {username} eliminada exitosamente.'})
        except Exception as e:
            return JsonResponse({'success': False, 'message': str(e)})
    
    access_request.delete()
    messages.success(request, f'Solicitud de acceso para {username} eliminada exitosamente.')
    return redirect('access_request_list')

@method_decorator(group_required('Admin', 'Digitador',  ), name='dispatch')
class RecordCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    model = FinancialRecord
    form_class = FinancialRecordForm
    template_name = 'records/records_form.html'
    success_url = reverse_lazy('record_list')
    success_message = "¡Registro financiero guardado exitosamente!"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Crear Registro'
        context['vendedores'] = FinancialRecord.objects.values_list('vendedor', flat=True).distinct()
        context['clientes'] = FinancialRecord.objects.values_list('cliente', flat=True).distinct()
        return context

@method_decorator(group_required('Admin' ), name='dispatch')
class FinancialRecordDetailView(LoginRequiredMixin, DetailView):
    model = FinancialRecord
    template_name = 'records/record_detail.html' # Usaremos este nuevo template
    context_object_name = 'record'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Detalle del Recibo #{self.object.id}'
        
        # Obtenemos el historial de cambios para este recibo
        history = history_with_deltas(self.object)
        context['history'] = history
        return context


@method_decorator(group_required('Admin', 'Facturador', 'Validador'), name='dispatch')
class RecordUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = FinancialRecord
    form_class = FinancialRecordUpdateForm
    template_name = 'records/records_form.html'
    success_url = reverse_lazy('record_list')
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs
    
    def  form_valid(self, form):
        if self.request.user.groups.filter(name='Facturador').exists():
            # Si el usuario es 'Facturador', se le asigna automáticamente como facturador
            # y el campo 'status' se establece en 'Facturado'.
            form.instance.facturador = self.request.user.username
            # form.instance.status = 'Facturado'
        
     
        return super().form_valid(form)
    

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Registro'
        context['vendedores'] = FinancialRecord.objects.values_list('vendedor', flat=True).distinct()
        context['clientes'] = FinancialRecord.objects.values_list('cliente', flat=True).distinct()
        history = history_with_deltas(self.object)
        context['history'] = history
        return context

@method_decorator(group_required('Admin'), name='dispatch')
class RecordDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = FinancialRecord
    template_name = 'records/record_confirm_delete.html'
    success_url = reverse_lazy('record_list')
    success_message = "¡Registro eliminado exitosamente!"

    def test_func(self):
        is_superuser = self.request.user.is_superuser
        if not is_superuser:
            logger.debug(f"Permission denied for user {self.request.user.username}: Not a superuser.")
        return is_superuser

    # Este método maneja las solicitudes DELETE (si el frontend las envía)
    def delete(self, request, *args, **kwargs):
        self.object = self.get_object()
        
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            try:
                if not self.test_func():
                    logger.debug(f"Permission denied during AJAX delete for user {request.user.username}.")
                    return JsonResponse({'success': False, 'message': 'No tienes permisos para realizar esta acción.'}, status=403)

                self.object.delete()
                logger.debug(f"Returning JSON success response for record {self.object.pk}")
                return JsonResponse({'success': True, 'message': self.success_message})
            except Exception as e:
                logger.debug(f"Error deleting record: {e}")
                return JsonResponse({'success': False, 'message': str(e)}, status=500)
        
        # Para solicitudes no-AJAX, procede con el comportamiento por defecto de DeleteView
        return super().delete(request, *args, **kwargs)

    # --- NUEVO MÉTODO POST PARA MANEJAR SOLICITUDES AJAX DESDE EL FRONTEND ---
    def post(self, request, *args, **kwargs):
        # Si la solicitud es AJAX, la manejamos de forma similar al método delete
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object() # Obtener el objeto antes de la eliminación
            try:
                if not self.test_func(): # Reutilizar la verificación de permisos
                    logger.debug(f"Permission denied during AJAX POST delete for user {request.user.username}.")
                    return JsonResponse({'success': False, 'message': 'No tienes permisos para realizar esta acción.'}, status=403)

                self.object.delete() # Eliminar el objeto
                messages.success(request, self.success_message) # Añadir mensaje de éxito
                logger.debug(f"Returning JSON success response for record {self.object.pk} via POST.")
                return JsonResponse({'success': True, 'message': self.success_message})
            except Exception as e:
                logger.debug(f"Error deleting record via POST: {e}")
                return JsonResponse({'success': False, 'message': str(e)}, status=500)
        
        # Para solicitudes POST no-AJAX, o si no es AJAX, se usa el comportamiento por defecto de DeleteView
        # que eliminará el objeto y redirigirá a success_url.
        return super().post(request, *args, **kwargs)


@method_decorator(never_cache, name='dispatch')
@method_decorator(group_required('Admin', 'Digitador'), name='dispatch')
class CreditCreateView(LoginRequiredMixin, CreateView):
    model = FinancialRecord
    form_class = CreditForm
    template_name = 'records/credit_form.html'
    success_url = reverse_lazy('credit_list') # O a donde quieras redirigir

    def post(self, request, *args, **kwargs):
        """
        Detecta el reenvío del mismo formulario antes de tocar los formularios: el
        clean() de CreditForm registra DuplicateRecordAttempt, así que si dejamos que
        se ejecute, un reintento de red ensucia la bandeja de duplicados.
        """
        prior = already_submitted(request)
        if prior is not None:
            return duplicate_response(
                request, prior.token, fallback_url_name='credit_list', noun='abono'
            )
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        """
        Pasa el objeto 'request' al formulario. Es crucial para que el formulario
        pueda acceder al usuario (self.request.user) al crear un DuplicateRecordAttempt.
        """
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Registrar Nuevo Abono'
        # Este flag se usará en la plantilla para mostrar el checkbox de confirmación
        context['show_confirm_duplicate'] = 'confirm_duplicate' in (self.request.POST or {})
        return context

    def form_valid(self, form):
        try:
            with transaction.atomic():
                claim = claim_submission(self.request, 'credit_create')

                # Asignamos el objeto a self.object para que la vista lo reconozca
                self.object = form.save(commit=False)
                credit = self.object # Podemos seguir usando 'credit' por legibilidad
                credit.uploaded_by = self.request.user
                # El estado ya se establece en el formulario, pero lo aseguramos aquí
                credit.payment_status = 'Pendiente' 
                credit.save()

                # Si el usuario confirmó un duplicado similar, creamos el registro de intento
                # que ya fue validado en el form.
                if form.cleaned_data.get('confirm_duplicate'):
                    serializable_data = {k: str(v) for k, v in form.cleaned_data.items()}
                    DuplicateRecordAttempt.objects.create(
                        user=self.request.user,
                        data=serializable_data,
                        attempt_type='SIMILAR',
                        is_resolved=True, # Lo marcamos como resuelto porque el usuario confirmó
                        resolved_by=self.request.user,
                        resolved_at=timezone.now()
                    )

                complete_submission(
                    claim,
                    result_url=reverse('credit_detail', args=[self.object.pk]),
                    result_pk=self.object.pk,
                    result_label=self.object.comprobante,
                )

        except DuplicateSubmission as exc:
            return duplicate_response(
                self.request, exc, fallback_url_name='credit_list', noun='abono'
            )

        except IntegrityError:
            form.add_error(
                None,
                'Ya existe un recibo con estos mismos datos (fecha, hora, comprobante, '
                'banco y valor). Revisa el listado de abonos antes de volver a intentar.'
            )
            return self.form_invalid(form)

        messages.success(self.request, 'Abono registrado exitosamente. Queda pendiente de aprobación.')
        # NO usamos super().form_valid(form): ModelFormMixin volvería a llamar
        # form.save(), guardando el abono dos veces y dejando una fila de historial
        # espuria. El objeto ya está guardado arriba, solo falta redirigir.
        return HttpResponseRedirect(self.get_success_url())

    def form_invalid(self, form):
        # Registrar en la bandeja el duplicado detectado en clean(). Solo se llega
        # aquí si la llave de idempotencia no vio un reenvío.
        # Segundo chequeo de reenvío. Con varios workers, dos POST del mismo formulario
        # pueden cruzarse: este pasó la fase 1 antes de que el otro confirmara, y su
        # clean() ya vio el recibo recién guardado. No es un duplicado: es el mismo envío.
        prior = already_submitted(self.request)
        if prior is not None:
            return duplicate_response(self.request, prior.token, noun='abono')
        flush_duplicate_attempts(self.request, [form])

        # Si el formulario es inválido específicamente por una advertencia de duplicado similar...
        if 'confirm_duplicate' in form.errors:
            # El mensaje de error ya viene formateado desde el formulario, así que lo usamos directamente.
            # El uso de safe es porque confiamos en el HTML generado en nuestro form.
            messages.warning(self.request, form.errors['confirm_duplicate'][0], extra_tags='safe')
            # Volvemos a renderizar el formulario, pero esta vez pasamos un flag
            # para que la plantilla sepa que debe mostrar el checkbox de confirmación.
            return self.render_to_response(self.get_context_data(form=form, show_confirm_duplicate=True))
        
        # Si hay errores que no son de campo (como el duplicado exacto)
        if form.non_field_errors():
            for error in form.non_field_errors():
                # Mostramos el error específico del formulario (que ya tiene formato HTML)
                messages.error(self.request, error, extra_tags='safe')
        else:
            # Mensaje genérico solo si no hay un error no-field más específico
            messages.error(self.request, 'Por favor, corrige los errores resaltados en el formulario.')
        
        return self.render_to_response(self.get_context_data(form=form))

@method_decorator(group_required('Admin', 'Digitador', 'Validador', 'Contabilidad', 'Facturador'), name='dispatch')
class CreditListView(LoginRequiredMixin, FilterView):
    model = FinancialRecord
    template_name = 'records/credit_list.html'
    context_object_name = 'credits'
    paginate_by = 50
    filterset_class = CreditFilter

    def get_queryset(self):
        """
        El queryset base sobre el cual se aplicarán los filtros.
        Obtenemos solo los abonos (registros sin transacción asociada).
        Modificado para incluir todos los FinancialRecords y optimizar la carga del cliente.
        """
        queryset = FinancialRecord.objects.all().order_by('-creado') # Eliminado el filtro transaction__isnull=True
        # Optimizar la carga de datos relacionados para evitar N+1 queries
        # Esto cargará el cliente directo y el cliente de la transacción en una sola consulta.
        return queryset.select_related(
            'cliente', 'transaction__cliente', 'transaction__transaction_type',
            'banco_llegada', 'uploaded_by'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Recibos'
        params = self.request.GET.copy()
        params.pop('page', None)
        context['querystring'] = params.urlencode()
        context['filter_params'] = context['querystring']

        user = self.request.user
        groups = user_group_names(user)
        context['can_validate'] = user.is_superuser or 'Validador' in groups
        context['can_review'] = user.is_superuser or bool(groups & {'Validador', 'Contabilidad'})
        context['can_open_detail'] = user.is_superuser or bool(
            groups & {'Admin', 'Digitador', 'Validador', 'Contabilidad'})
        # Suma de lo filtrado (todas las páginas): una consulta, no depende de las filas.
        filtered = context['filter'].qs.order_by().values('pk')
        context['total_valor'] = FinancialRecord.objects.filter(pk__in=filtered).aggregate(
            total=Sum('valor'))['total'] or Decimal('0')
        return context

    def get_template_names(self):
        # Las peticiones HTMX (filtros en vivo, paginación) reciben solo la tabla.
        if self.request.headers.get('HX-Request'):
            return ['records/partials/credits_table.html']
        return [self.template_name]
    

@method_decorator(group_required('Admin', 'Digitador',  'Validador', 'Contabilidad'), name='dispatch')
class CreditDetailView(LoginRequiredMixin, DetailView): # Añadido decorador de grupo
    model = FinancialRecord # Cambiado de Transaction a FinancialRecord
    template_name = 'records/credit_detail.html'
    context_object_name = 'credit' # Cambiado de 'transaction' a 'credit'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        if 'note_form' not in kwargs:
            context['note_form'] = NoteUpdateForm(instance=self.object)
        
        # Historial de cambios para el FinancialRecord (abono)
        history = history_with_deltas(self.object)
        context['history'] = history
        
        # Obtener el cliente usando el método display_client para asegurar que siempre se muestre
        client = self.object.display_client()
        if client and client != "N/A":
            context['client'] = client

        # Añadir la lista de bancos para el menú desplegable de edición en línea
        if self.request.user.is_superuser:
            context['banks'] = Bank.objects.all()
            context['origenes'] = OrigenTransaccion.objects.all()
        
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        note_form = NoteUpdateForm(request.POST, instance=self.object)

        if note_form.is_valid():
            note_form.save()
            messages.success(request, 'Nota actualizada correctamente.')
            return redirect('credit_detail', pk=self.object.pk)
        else:
            context = self.get_context_data(note_form=note_form)
            return self.render_to_response(context)
##
@method_decorator(group_required('Admin'), name='dispatch')
class PaymentDocumentCreateView(LoginRequiredMixin, CreateView):
    model = PaymentDocument
    form_class = PaymentDocumentForm
    template_name = 'records/payment_document_form.html'
    success_url = reverse_lazy('payment_document_list')

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            form = self.get_form()
            html_form = render_to_string('records/payment_document_form.html', {'form': form, 'title': 'Crear Nuevo Documento de Pago'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/payment_document_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            payment_document = form.save()
            return JsonResponse({'success': True, 'id': payment_document.id, 'name': payment_document.name, 'message': 'Documento de Pago creado exitosamente!'})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/payment_document_form.html', {'form': form, 'title': 'Crear Nuevo Documento de Pago'}, request=self.request)})
        
        self.template_name = 'records/payment_document_form_standalone.html'
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Crear Nuevo Documento de Pago'
        return context

@method_decorator(group_required('Admin'), name='dispatch')
class PaymentDocumentUpdateView(LoginRequiredMixin, UserPassesTestMixin, SuccessMessageMixin, UpdateView):
    model = PaymentDocument
    form_class = PaymentDocumentForm
    template_name = 'records/payment_document_form.html'
    success_url = reverse_lazy('payment_document_list')
    success_message = "¡Banco actualizado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            form = self.get_form()
            html_form = render_to_string('records/payment_document_form.html', {'form': form, 'title': 'Editar Banco'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/payment_document_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Banco'
        return context

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            payment_document = form.save()
            return JsonResponse({'success': True, 'id': payment_document.id, 'name': payment_document.name, 'message': self.success_message})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/payment_document_form.html', {'form': form, 'title': self.get_context_data()['title']}, request=self.request)})
        
        self.template_name = 'records/payment_document_form_standalone.html'
        return super().form_invalid(form)

@method_decorator(group_required('Admin'), name='dispatch')
class PaymentDocumentDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = PaymentDocument
    template_name = 'records/payment_document_confirm_delete.html'
    success_url = reverse_lazy('payment_document_list')
    success_message = "¡Banco eliminado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            context = self.get_context_data(object=self.object)
            html_form = render_to_string(self.template_name, context, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            self.object.delete()
            messages.success(self.request, self.success_message)
            return JsonResponse({'success': True, 'message': self.success_message})
        return super().post(request, *args, **kwargs)


class PaymentDocumentListView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    model = PaymentDocument
    template_name = 'records/payment_document_list.html'
    context_object_name = 'payment_documents'

    def test_func(self):
        return self.request.user.is_superuser





@method_decorator(group_required('Admin'), name='dispatch')
class BankCreateView(LoginRequiredMixin, CreateView):
    model = Bank
    form_class = BankForm
    template_name = 'records/bank_form.html'
    success_url = reverse_lazy('bank_list')

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            form = self.get_form()
            html_form = render_to_string('records/bank_form.html', {'form': form, 'title': 'Crear Nuevo Banco'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/bank_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            bank = form.save()
            return JsonResponse({'success': True, 'id': bank.id, 'name': bank.name, 'message': 'Banco creado exitosamente!'})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/bank_form.html', {'form': form, 'title': 'Crear Nuevo Banco'}, request=self.request)})
        
        self.template_name = 'records/bank_form_standalone.html'
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Crear Nuevo Banco'
        return context

@method_decorator(group_required('Admin'), name='dispatch')
class BankUpdateView(LoginRequiredMixin, UserPassesTestMixin, SuccessMessageMixin, UpdateView):
    model = Bank
    form_class = BankForm
    template_name = 'records/bank_form.html'
    success_url = reverse_lazy('bank_list')
    success_message = "¡Banco actualizado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            form = self.get_form()
            html_form = render_to_string('records/bank_form.html', {'form': form, 'title': 'Editar Banco'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/bank_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Banco'
        return context

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            bank = form.save()
            return JsonResponse({'success': True, 'id': bank.id, 'name': bank.name, 'message': self.success_message})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/bank_form.html', {'form': form, 'title': self.get_context_data()['title']}, request=self.request)})
        
        self.template_name = 'records/bank_form_standalone.html'
        return super().form_invalid(form)

@method_decorator(group_required('Admin'), name='dispatch')
class BankDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = Bank
    template_name = 'records/bank_confirm_delete.html'
    success_url = reverse_lazy('bank_list')
    success_message = "¡Banco eliminado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            context = self.get_context_data(object=self.object)
            html_form = render_to_string(self.template_name, context, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            self.object.delete()
            messages.success(self.request, self.success_message)
            return JsonResponse({'success': True, 'message': self.success_message})
        return super().post(request, *args, **kwargs)


class BankListView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    model = Bank
    template_name = 'records/bank_list.html'
    context_object_name = 'banks'

    def test_func(self):
        return self.request.user.is_superuser
    
    
@method_decorator(group_required('Admin'), name='dispatch')
class ClientUpdateView(LoginRequiredMixin, UserPassesTestMixin, SuccessMessageMixin, UpdateView):
    model = Client
    form_class = ClientForm
    template_name = 'records/Client_form.html'
    success_url = reverse_lazy('Client_list')
    success_message = "¡Cliente actualizado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            form = self.get_form()
            html_form = render_to_string('records/Client_form.html', {'form': form, 'title': 'Editar Cliente'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/Client_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Cliente'
        return context

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            try:
                Client = form.save()
            except IntegrityError:
                return JsonResponse({'success': False, 'form_html': render_to_string('records/Client_form.html', {'form': form, 'title': self.get_context_data()['title']}, request=self.request)})
            return JsonResponse({'success': True, 'id': Client.id, 'name': Client.name, 'message': self.success_message})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/Client_form.html', {'form': form, 'title': self.get_context_data()['title']}, request=self.request)})
        
        self.template_name = 'records/Client_form_standalone.html'
        return super().form_invalid(form)

@method_decorator(group_required('Admin'), name='dispatch')
class ClientDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = Client
    template_name = 'records/Client_confirm_delete.html'
    success_url = reverse_lazy('Client_list')
    success_message = "¡Cliente eliminado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            context = self.get_context_data(object=self.object)
            html_form = render_to_string(self.template_name, context, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            try:
                self.object.delete()
                messages.success(self.request, self.success_message)
                return JsonResponse({'success': True, 'message': self.success_message})
            except (IntegrityError, ProtectedError):
                # Este error ocurre si el cliente está asociado a transacciones (on_delete=PROTECT)
                error_message = f'No se puede eliminar el cliente "{self.object.name}" porque tiene transacciones asociadas.'
                return JsonResponse({'success': False, 'message': error_message}, status=400)
            except Exception as e:
                # Captura cualquier otro error inesperado
                return JsonResponse({'success': False, 'message': str(e)}, status=500)
        return super().post(request, *args, **kwargs)

@method_decorator(group_required('Admin', 'Digitador'), name='dispatch')
# class ClientListView(LoginRequiredMixin, UserPassesTestMixin, FilterView):
class ClientListView(LoginRequiredMixin, FilterView):
    model = Client
    template_name = 'records/Client_list.html'
    context_object_name = 'clients' # Cambiado a 'clients' para seguir convenciones
    filterset_class = ClientFilter
    paginate_by = 50 # Mostraremos 50 clientes por página

    # def test_func(self):
    #     return self.request.user.is_superuser
    
    def get_queryset(self):
        # Ordenamos por nombre para una visualización consistente
        return super().get_queryset().order_by('name')
    

@user_passes_test(lambda u: u.is_superuser)
def bulk_client_upload(request):
    if request.method == 'POST':
        form = BulkClientUploadForm(request.POST, request.FILES)
        if form.is_valid():
            file = request.FILES['file']
            import pandas as pd

            try:
                # Reiniciar el puntero del archivo por si se leyó antes
                file.seek(0)
                df = pd.read_excel(file)
            except Exception:
                try:
                    # Si falla, intentar leer como CSV
                    file.seek(0)
                    df = pd.read_csv(file)
                except Exception as e:
                    messages.error(request, f"No se pudo leer el archivo. Asegúrate de que sea un Excel o CSV válido. Error: {e}")
                    return redirect('Client_list')

            # Validar que las columnas 'name' y 'dni' existan
            required_columns = ['name', 'dni']
            if not all(col in df.columns for col in required_columns):
                messages.error(request, "El archivo debe contener las columnas 'name' y 'dni'.")
                return redirect('Client_list')

            # Eliminar filas donde 'name' o 'dni' son nulos
            df.dropna(subset=['name', 'dni'], inplace=True)

            if df.empty:
                messages.warning(request, "El archivo no contiene registros válidos para procesar.")
                return redirect('Client_list')

            total_rows = len(df)
            messages.info(request, f"Archivo leído correctamente. Se procesarán {total_rows} registros.")

            # Iterar sobre las filas del DataFrame y crear los clientes
            created_count = 0
            duplicates_count = 0
            error_count = 0

            for index, row in df.iterrows():
                # Limpiar datos de espacios en blanco
                name = str(row['name']).strip()
                dni = str(row['dni']).strip()

                if not name or not dni:
                    error_count += 1
                    continue

                # Verificar si ya existe un cliente con el mismo DNI
                if Client.objects.filter(dni=dni).exists():
                    duplicates_count += 1
                else:
                    try:
                        Client.objects.create(name=name, dni=dni)
                        created_count += 1
                    except Exception as e:
                        messages.error(request, f"Error al crear el cliente {name} (DNI: {dni}): {e}")
                        error_count += 1
            
            # Construir mensaje final
            message = f"Proceso finalizado. Clientes nuevos: {created_count}. Duplicados omitidos: {duplicates_count}. Errores: {error_count}."
            messages.success(request, message)
            return redirect('Client_list')
    else:
        form = BulkClientUploadForm()

    return render(request, 'records/client_bulk_upload_page.html', {'form': form})



@method_decorator(group_required('Admin', 'Digitador'), name='dispatch')
class ClientCreateView(LoginRequiredMixin, CreateView):
    model = Client
    form_class = ClientForm
    template_name = 'records/Client_form.html'
    success_url = reverse_lazy('Client_list')

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            form = self.get_form()
            html_form = render_to_string('records/Client_form.html', {'form': form, 'title': 'Crear Nuevo Cliente'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/Client_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            try:
                Client = form.save()
            except IntegrityError:
                return JsonResponse({'success': False, 'form_html': render_to_string('records/Client_form.html', {'form': form, 'title': 'Crear Nuevo Cliente'}, request=self.request)})
            return JsonResponse({'success': True, 'id': Client.id, 'name': Client.name, 'message': '¡Cliente creado exitosamente!'})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/Client_form.html', {'form': form, 'title': 'Crear Nuevo Cliente'}, request=self.request)})
        
        self.template_name = 'records/Client_form_standalone.html'
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Crear Nuevo Cliente'
        return context
    
@method_decorator(group_required('Admin'), name='dispatch')
class OrigenTransaccionCreateView(LoginRequiredMixin, CreateView):
    model = OrigenTransaccion
    form_class = OrigenTransaccionForm
    template_name = 'records/origen_transaccion_form.html'
    success_url = reverse_lazy('origen_transaccion_list')

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            form = self.get_form()
            html_form = render_to_string('records/origen_transaccion_form.html', {'form': form, 'title': 'Crear Nuevo Origen de Transacción'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/origen_transaccion_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            origen_transaccion = form.save()
            return JsonResponse({'success': True, 'id': origen_transaccion.id, 'name': origen_transaccion.name, 'message': '¡Origen de Transacción creado exitosamente!'})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/origen_transaccion_form.html', {'form': form, 'title': 'Crear Nuevo Origen de Transacción'}, request=self.request)})
        
        self.template_name = 'records/origen_transaccion_form_standalone.html'
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Crear Nuevo Origen de Transacción'
        return context

@method_decorator(group_required('Admin'), name='dispatch')
class OrigenTransaccionUpdateView(LoginRequiredMixin, UserPassesTestMixin, SuccessMessageMixin, UpdateView):
    model = OrigenTransaccion
    form_class = OrigenTransaccionForm
    template_name = 'records/origen_transaccion_form.html'
    success_url = reverse_lazy('origen_transaccion_list')
    success_message = "¡Origen de Transacción actualizado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            form = self.get_form()
            html_form = render_to_string('records/origen_transaccion_form.html', {'form': form, 'title': 'Editar Origen de Transacción'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/origen_transaccion_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Origen de Transacción'
        return context

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            origen_transaccion = form.save()
            return JsonResponse({'success': True, 'id': origen_transaccion.id, 'name': origen_transaccion.name, 'message': self.success_message})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/origen_transaccion_form.html', {'form': form, 'title': self.get_context_data()['title']}, request=self.request)})
        
        self.template_name = 'records/origen_transaccion_form_standalone.html'
        return super().form_invalid(form)

@method_decorator(group_required('Admin'), name='dispatch')
class OrigenTransaccionDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = OrigenTransaccion
    template_name = 'records/origen_transaccion_confirm_delete.html'
    success_url = reverse_lazy('origen_transaccion_list')
    success_message = "¡Origen de Transacción eliminado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            context = self.get_context_data(object=self.object)
            html_form = render_to_string(self.template_name, context, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            self.object.delete()
            messages.success(self.request, self.success_message)
            return JsonResponse({'success': True, 'message': self.success_message})
        return super().post(request, *args, **kwargs)

class OrigenTransaccionListView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    model = OrigenTransaccion
    template_name = 'records/origen_transaccion_list.html'
    context_object_name = 'origen_transacciones'

    def test_func(self):
        return self.request.user.is_superuser


@method_decorator(group_required('Admin'), name='dispatch')
class SellerCreateView(LoginRequiredMixin, CreateView):
    model = Seller
    form_class = SellerForm
    template_name = 'records/seller_form.html'
    success_url = reverse_lazy('seller_list')

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            form = self.get_form()
            html_form = render_to_string('records/seller_form.html', {'form': form, 'title': 'Crear Nuevo Vendedor'}, request=request)
            return HttpResponse(html_form)
        self.template_name = 'records/seller_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            vendedor = form.save()
            return JsonResponse({'success': True, 'id': vendedor.id, 'name': vendedor.name, 'message': '¡Vendedor creado exitosamente!'})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/seller_form.html', {'form': form, 'title': 'Crear Nuevo Vendedor'}, request=self.request)})
        self.template_name = 'records/seller_form_standalone.html'
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Crear Nuevo Vendedor'
        return context


@method_decorator(group_required('Admin'), name='dispatch')
class SellerUpdateView(LoginRequiredMixin, UserPassesTestMixin, SuccessMessageMixin, UpdateView):
    model = Seller
    form_class = SellerForm
    template_name = 'records/seller_form.html'
    success_url = reverse_lazy('seller_list')
    success_message = "¡Vendedor actualizado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser
    
    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            form = self.get_form()
            html_form = render_to_string('records/seller_form.html', {'form': form, 'title': 'Editar Vendedor'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/seller_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Vendedor'
        return context

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            vendedor = form.save()
            return JsonResponse({'success': True, 'id': vendedor.id, 'name': vendedor.name, 'message': self.success_message})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/seller_form.html', {'form': form, 'title': self.get_context_data()['title']}, request=self.request)})
        
        self.template_name = 'records/seller_form_standalone.html'
        return super().form_invalid(form)

@method_decorator(group_required('Admin'), name='dispatch')
class SellerDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = Seller
    template_name = 'records/seller_confirm_delete.html'
    success_url = reverse_lazy('seller_list')
    success_message = "¡Vendedor eliminado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser
    
    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            context = self.get_context_data(object=self.object)
            html_form = render_to_string(self.template_name, context, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            self.object.delete()
            messages.success(self.request, self.success_message)
            return JsonResponse({'success': True, 'message': self.success_message})
        return super().post(request, *args, **kwargs)

class SellerListView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    model = Seller
    template_name = 'records/seller_list.html'
    context_object_name = 'Sellers'

    def test_func(self):
        return self.request.user.is_superuser


@method_decorator(group_required('Admin'), name='dispatch')
class TransactionTypeCreateView(LoginRequiredMixin, CreateView):
    model = TransactionType
    form_class = TransactionTypeForm
    template_name = 'records/TransactionType_form.html'
    success_url = reverse_lazy('TransactionType_list')

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            form = self.get_form()
            html_form = render_to_string('records/TransactionType_form.html', {'form': form, 'title': 'Crear Tipo de Transacción'}, request=request)
            return HttpResponse(html_form)
        self.template_name = 'records/TransactionType_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            vendedor = form.save()
            return JsonResponse({'success': True, 'id': vendedor.id, 'name': vendedor.name, 'message': '¡Tipo de Transacción creado exitosamente!'})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/TransactionType_form.html', {'form': form, 'title': 'Crear Tipo de Transacción'}, request=self.request)})
        self.template_name = 'records/TransactionType_form_standalone.html'
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Crear Tipo de Transacción'
        return context


# Vista para actualizar Vendedores
@method_decorator(group_required('Admin'), name='dispatch')
class TransactionTypeUpdateView(LoginRequiredMixin, UserPassesTestMixin, SuccessMessageMixin, UpdateView):
    model = TransactionType
    form_class = TransactionTypeForm
    template_name = 'records/TransactionType_form.html'
    success_url = reverse_lazy('TransactionType_list')
    success_message = "¡Tipo Transacción actualizado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser
    
    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            form = self.get_form()
            html_form = render_to_string('records/TransactionType_form.html', {'form': form, 'title': 'Editar Tipo Transacción'}, request=request)
            return HttpResponse(html_form)
        
        self.template_name = 'records/TransactionType_form_standalone.html'
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Tipo Transacción'
        return context

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            vendedor = form.save()
            return JsonResponse({'success': True, 'id': vendedor.id, 'name': vendedor.name, 'message': self.success_message})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string('records/TransactionType_form.html', {'form': form, 'title': self.get_context_data()['title']}, request=self.request)})
        
        self.template_name = 'records/TransactionType_form_standalone.html'
        return super().form_invalid(form)

# Vista para eliminar Vendedores
@method_decorator(group_required('Admin'), name='dispatch')
class TransactionTypeDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = TransactionType
    template_name = 'records/TransactionType_confirm_delete.html'
    success_url = reverse_lazy('TransactionType_list')
    success_message = "¡Tipo Transacción eliminado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser
    
    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            context = self.get_context_data(object=self.object)
            html_form = render_to_string(self.template_name, context, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            self.object.delete()
            messages.success(self.request, self.success_message)
            return JsonResponse({'success': True, 'message': self.success_message})
        return super().post(request, *args, **kwargs)

@method_decorator(group_required('Admin'), name='dispatch')
class TransactionTypeListView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    model = TransactionType
    template_name = 'records/TransactionType_list.html'
    context_object_name = 'TransactionTypes'

    def test_func(self):
        return self.request.user.is_superuser



@method_decorator(group_required('Admin', 'Digitador', 'Facturador', 'Validador', 'Contabilidad'), name='dispatch')
class TransactionListView(LoginRequiredMixin, FilterView):
    model = Transaction
    template_name = 'records/records_list.html'
    context_object_name = 'object_list'
    filterset_class = TransactionFilter
    paginate_by = 50

    def get_queryset(self):
        """
        Modifica el queryset para optimizar la vista por defecto.
        - Por defecto: Muestra solo transacciones 'Pendientes' O con recibos no aprobados.
        - Para Facturadores: Aplica la lógica de mostrar solo transacciones listas para facturar.
        """
        queryset = super().get_queryset()
        user = self.request.user

        # El estado por defecto (Pendiente) lo aplica el propio filtro: ver
        # get_filterset_kwargs().

        # Lógica específica para el rol 'Facturador'
        if user.groups.filter(name='Facturador').exists() and not user.is_superuser:
            queryset = queryset.annotate(
                num_receipts=Count('receipts'),
                num_approved_receipts=Count('receipts', filter=Q(receipts__payment_status='Aprobado'))
            ).filter(num_receipts__gt=0, num_receipts=F('num_approved_receipts'))

        # Todo lo que pinta la tabla llega en 3 consultas fijas (transacciones,
        # recibos y sus catálogos), sin importar cuántas filas tenga la página.
        return queryset.select_related(
            'cliente', 'vendedor', 'transaction_type'
        ).prefetch_related(
            Prefetch(
                'receipts',
                queryset=FinancialRecord.objects.select_related('banco_llegada', 'origen_transaccion'),
            )
        ).order_by('-id')

    # Filtros que viven en el panel «Más filtros».
    ADVANCED_FILTERS = ('vendedor', 'facturador', 'numero_factura', 'valor',
                        'transaction_type', 'origen_transaccion')

    def get_filterset_kwargs(self, filterset_class):
        """
        Sin `status` en la URL la lista muestra las Pendientes. Se inyecta en los
        datos del filtro (en vez de filtrar el queryset aparte) para que el
        desplegable «Estado» muestre lo que de verdad se está viendo. `status=`
        vacío sigue significando «todas».
        """
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = self.request.GET.copy()
        if 'status' not in data:
            data['status'] = 'Pendiente'
        kwargs['data'] = data
        self.effective_filters = data
        return kwargs

    def get_template_names(self):
        # HTMX (filtros en vivo y paginación) solo necesita la tabla.
        if self.request.headers.get('HX-Request'):
            return ['records/partials/transactions_table.html']
        return super().get_template_names()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Filtros vigentes sin la página: para paginar y para que el reporte CSV
        # exporte exactamente lo que se ve en pantalla.
        params = self.effective_filters.copy()
        params.pop('page', None)
        context['querystring'] = params.urlencode()
        context['has_advanced_filters'] = any(params.get(name) for name in self.ADVANCED_FILTERS)
        # «Pendiente» puesto por omisión (nadie eligió estado): si la persona busca por
        # factura, cliente, etc., la interfaz pasa a «Todas», como hacía el formulario
        # anterior. Si no, buscar una factura —que está Facturada— no encontraba nada.
        context['status_is_default'] = 'status' not in self.request.GET
        # Total de recibos y diferencia calculados sobre los recibos ya precargados.
        # Las propiedades Transaction.receipts_total / .difference lanzan un
        # aggregate cada vez que se nombran: en la plantilla eran hasta 5 consultas
        # por fila.
        transactions = list(context['object_list'])
        for t in transactions:
            t.receipts_total_calc = sum(
                (r.valor for r in t.receipts.all() if r.valor is not None), Decimal('0.00')
            )
            t.difference_calc = t.expected_amount - t.receipts_total_calc
        context['object_list'] = transactions
        return context

@method_decorator(group_required('Admin', 'Validador', 'Facturador','Digitador', 'Contabilidad'), name='dispatch')
class TransactionDetailView(LoginRequiredMixin, DetailView):
    model = Transaction
    template_name = 'records/transaction_detail.html'
    context_object_name = 'transaction'

    def get_queryset(self):
        """
        Optimiza la consulta para incluir los datos del cliente y vendedor.
        """
        return super().get_queryset().select_related('cliente', 'vendedor')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # History for the Transaction itself
        transaction_history = history_with_deltas(self.object)
        context['transaction_history'] = transaction_history

        # History for each associated FinancialRecord
        receipts_with_history = []
        for receipt in self.object.receipts.all():
            receipt_history = history_with_deltas(receipt)
            receipts_with_history.append({
                'receipt': receipt,
                'history': receipt_history
            })
        context['receipts_with_history'] = receipts_with_history

        return context

FinancialRecordInlineFormSet = inlineformset_factory(
    Transaction,
    FinancialRecord,
    form=FinancialRecordForm, # Assuming FinancialRecordForm is suitable for editing
    extra=0, # Start with zero empty forms
    can_delete=True
)


@method_decorator(never_cache, name='dispatch')
class TransactionUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Transaction
    form_class = TransactionForm
    template_name = 'records/transaction_form.html'
    success_url = reverse_lazy('record_list')
    success_message = "¡Transacción actualizada exitosamente!"

    def post(self, request, *args, **kwargs):
        """
        Detecta el reenvío del mismo formulario antes de construir el formset: el
        clean() de FinancialRecordForm registra DuplicateRecordAttempt, y basta
        acceder a form.errors para dispararlo.
        """
        prior = already_submitted(request)
        if prior is not None:
            return duplicate_response(request, prior.token, noun='cambio')
        return super().post(request, *args, **kwargs)

    def get_queryset(self):
        """
        Optimiza la consulta para incluir los datos del cliente y vendedor.
        """
        return super().get_queryset().select_related('cliente', 'vendedor')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Transacción'
        user_groups = list(self.request.user.groups.values_list('name', flat=True))
        context['user_groups'] = user_groups
        context['is_admin'] = self.request.user.is_superuser
        context['is_digitador'] = 'Digitador' in user_groups
        context['is_validador'] = 'Validador' in user_groups
        context['is_facturador'] = 'Facturador' in user_groups

        
        transaction = self.get_object()
        total_receipts_amount = sum(receipt.valor for receipt in transaction.receipts.all() if receipt.valor)
        
        expected_amount = transaction.expected_amount or 0
        difference = expected_amount - total_receipts_amount
        
        context['total_receipts_amount'] = total_receipts_amount
        context['difference'] = difference

        # Obtener abonos/créditos disponibles para este cliente
        available_credits = []
        if transaction.cliente:
            available_credits = FinancialRecord.objects.filter(
                cliente=transaction.cliente,
                payment_status__in=['Aprobado', 'Pendiente'],
                transaction__isnull=True
            )
        context['available_credits'] = available_credits

        if self.request.POST:
            context['formset'] = FinancialRecordInlineFormSet(self.request.POST, instance=self.object, form_kwargs={'request': self.request})
        else:
            context['formset'] = FinancialRecordInlineFormSet(instance=self.object, form_kwargs={'request': self.request})
        return context
    
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def form_valid(self, form):
        context = self.get_context_data()
        formset = context['formset']
        is_facturador = self.request.user.groups.filter(name='Facturador').exists()
        is_superuser = self.request.user.is_superuser

        has_similar_duplicate_warning = any('confirm_duplicate' in fs_form.errors for fs_form in formset)

        if formset.is_valid():
            if has_similar_duplicate_warning:
                messages.warning(
                    self.request,
                    'Se detectaron posibles duplicados en los recibos. Por favor, revisa las advertencias.'
                )
                return self.render_to_response(
                    self.get_context_data(form=form, formset=formset, show_confirm_duplicate=True)
                )

            try:
                with transaction.atomic():
                    claim = claim_submission(self.request, 'transaction_update')
                    self.object = form.save(commit=False)

                    # ------------------- INICIO: Nueva lógica para asignar facturador -------------------
                    # Verificamos si el estado cambió a 'Facturado' o si se añadió un número de factura.
                    # 'form.changed_data' nos dice qué campos del formulario han cambiado.
                
                    status_changed_to_billed = 'status' in form.changed_data and form.cleaned_data.get('status') == 'Facturado'
                    invoice_number_added = 'numero_factura' in form.changed_data and form.cleaned_data.get('numero_factura')

                    # Un formulario que llega con «Facturador» vacío no borra a quien ya facturó.
                    # Pasaba con los administradores (tienen ese campo editable): un doble envío o
                    # una pestaña abierta desde antes de facturar lo dejaban en blanco.
                    stored_facturador = (Transaction.objects.filter(pk=self.object.pk)
                                         .values_list('facturador', flat=True).first())
                    if not (self.object.facturador or '').strip() and stored_facturador:
                        self.object.facturador = stored_facturador

                    # Si se cumple alguna de las condiciones, el usuario actual es el facturador.
                    if status_changed_to_billed or invoice_number_added:
                        self.object.facturador = self.request.user.username
                    elif ((self.object.numero_factura or '').strip()
                          and not (self.object.facturador or '').strip()
                          and (is_superuser or is_facturador)):
                        # Tiene factura pero nadie quedó como facturador: lo asume quien
                        # factura y guarda ahora.
                        self.object.facturador = self.request.user.username
                    # -------------------- FIN: Nueva lógica para asignar facturador ---------------------

                    # Solo se guarda (y solo queda en el historial) si de verdad cambió algo:
                    # pulsar «Guardar» sin tocar nada no debe figurar como una modificación.
                    # Se compara contra lo guardado y no con form.has_changed(): los roles
                    # de solo lectura no envían todos los campos y el formulario los daría
                    # por cambiados.
                    stored = Transaction.objects.get(pk=self.object.pk)
                    if any(getattr(stored, f.attname) != getattr(self.object, f.attname)
                           for f in Transaction._meta.concrete_fields if f.name != 'updated_at'):
                        self.object.save()

                    # 🔹 Desvincular recibos marcados
                    credit_ids_to_unlink = self.request.POST.getlist('unlink_credit')
                    if credit_ids_to_unlink:
                        # Filtramos solo los recibos que pertenecen a esta transacción
                        receipts_to_unlink = self.object.receipts.filter(pk__in=credit_ids_to_unlink)
                        for receipt in receipts_to_unlink:
                            receipt.cliente = self.object.cliente # ¡CLAVE! Asignamos el cliente de la transacción al recibo.
                            receipt.transaction = None # Rompemos el vínculo
                            receipt.save()

                    # 🔹 Aplicar abonos seleccionados a esta transacción
                    credit_ids_to_apply = self.request.POST.getlist('apply_credit')
                    if credit_ids_to_apply:
                        credits = FinancialRecord.objects.filter(pk__in=credit_ids_to_apply)
                        for credit in credits:
                            # Doble chequeo para seguridad: el abono debe pertenecer al cliente y no tener transacción asignada
                            if credit.cliente == self.object.cliente and credit.transaction is None:
                                credit.transaction = self.object
                                credit.save()

                    # 🔹 Lógica de guardado del formset según rol
                    if is_facturador and not is_superuser:
                        # El Facturador SOLO puede actualizar 'comprobante' y 'payment_document'
                        # en recibos EXISTENTES. No puede crear ni borrar recibos.
                        for receipt_form in formset:
                            if receipt_form.instance.pk and receipt_form.has_changed():
                                update_fields = {}
                                new_comprobante = receipt_form.cleaned_data.get('comprobante', '').strip()
                                if new_comprobante:
                                    update_fields['comprobante'] = new_comprobante
                                new_payment_doc = receipt_form.cleaned_data.get('payment_document')
                                # El campo es nullable, permitimos asignar None para borrar la selección
                                if 'payment_document' in receipt_form.changed_data:
                                    update_fields['payment_document'] = new_payment_doc
                                if update_fields:
                                    # .update() no dispara auto_now: sin esto la API no
                                    # vería el cambio en ?updated_since=.
                                    update_fields['modificado'] = timezone.now()
                                    FinancialRecord.objects.filter(
                                        pk=receipt_form.instance.pk
                                    ).update(**update_fields)
                    elif not is_facturador or is_superuser:
                        # Admin / Digitador: acceso completo al formset
                        formset.instance = self.object
                    
                        is_validador = 'Validador' in user_group_names(self.request.user)
                        for receipt_form in formset:
                            # Recibos que YA existen, con un rol que no es administrador: no
                            # se reescriben con lo que traía la pantalla. Esa pantalla pudo
                            # abrirse hace rato y traer el estado viejo (Pendiente): al
                            # guardar, deshacía la aprobación que el Validador hizo después.
                            # Lo único que cambia es el estado del pago, solo si es
                            # Validador y solo si lo movió en ESTA pantalla.
                            if receipt_form.instance.pk and not is_superuser:
                                if (is_validador and receipt_form.cleaned_data
                                        and 'payment_status' in receipt_form.changed_data):
                                    actual = FinancialRecord.objects.get(pk=receipt_form.instance.pk)
                                    actual.payment_status = receipt_form.cleaned_data['payment_status']
                                    actual.save(update_fields=['payment_status', 'modificado'])
                                continue
                            if receipt_form.has_changed() and receipt_form.cleaned_data:
                                if receipt_form.cleaned_data.get('DELETE'):
                                    if receipt_form.instance.pk:
                                        receipt_form.instance.delete()
                                else:
                                    receipt = receipt_form.save(commit=False)
                                    is_new = not receipt.pk
                                
                                    if is_new:
                                        receipt.uploaded_by = self.request.user
                                
                                    receipt.transaction = self.object
                                    receipt.save()

                                    if receipt_form.cleaned_data.get('confirm_duplicate') and is_new:
                                        serializable_data = {k: str(v) for k, v in receipt_form.cleaned_data.items()}
                                        DuplicateRecordAttempt.objects.create(
                                            user=self.request.user,
                                            data=serializable_data,
                                            attempt_type='SIMILAR',
                                            is_resolved=True,
                                            resolved_by=self.request.user,
                                            resolved_at=timezone.now()
                                        )

                    complete_submission(
                        claim,
                        result_url=reverse('transaction_update', args=[self.object.pk]),
                        result_pk=self.object.pk,
                        result_label=self.object.unique_transaction_id,
                    )

            except DuplicateSubmission as exc:
                return duplicate_response(request=self.request, token_or_exc=exc, noun='cambio')

            except IntegrityError:
                messages.error(
                    self.request,
                    'No se pudo guardar porque uno de los recibos ya existe (misma fecha, '
                    'hora, comprobante, banco y valor). Revisa los recibos de la '
                    'transacción antes de volver a intentar.'
                )
                return self.render_to_response(
                    self.get_context_data(form=form, formset=formset)
                )

            messages.success(self.request, self.success_message)
            # Tiene número de factura pero el estado no avanzó: recordarlo a quien puede cambiarlo.
            if ((is_superuser or is_facturador) and (self.object.numero_factura or '').strip()
                    and self.object.status == 'Pendiente'):
                messages.warning(
                    self.request,
                    f'La transacción {self.object.unique_transaction_id} ya tiene la factura '
                    f'{self.object.numero_factura}, pero sigue en «Pendiente». '
                    'Cambia el estado a «Facturado».'
                )
            return redirect(self.get_success_url())

        else:
            # Segundo chequeo de reenvío. Con varios workers, dos POST del mismo formulario
            # pueden cruzarse: este pasó la fase 1 antes de que el otro confirmara, y su
            # clean() ya vio el recibo recién guardado. No es un duplicado: es el mismo envío.
            prior = already_submitted(self.request)
            if prior is not None:
                return duplicate_response(self.request, prior.token, noun='cambio')
            flush_duplicate_attempts(self.request, formset.forms)
            messages.error(self.request, 'Por favor, corrija los errores en el formulario.')
            return self.render_to_response(self.get_context_data(form=form, formset=formset))

    
    def form_invalid(self, form):
        # Segundo chequeo de reenvío. Con varios workers, dos POST del mismo formulario
        # pueden cruzarse: este pasó la fase 1 antes de que el otro confirmara, y su
        # clean() ya vio el recibo recién guardado. No es un duplicado: es el mismo envío.
        prior = already_submitted(self.request)
        if prior is not None:
            return duplicate_response(self.request, prior.token, noun='cambio')
        messages.error(self.request, 'Por favor, corrija los errores en el formulario de la transacción.')
        context = self.get_context_data(form=form)
        formset = context['formset']
        flush_duplicate_attempts(self.request, formset.forms)

        has_similar_duplicate_warning = False
        for fs_form in formset:
            if 'confirm_duplicate' in fs_form.errors:
                has_similar_duplicate_warning = True
                break
        
        if has_similar_duplicate_warning:
            messages.warning(self.request, 'Se detectaron posibles duplicados en los recibos. Por favor, revisa las advertencias y marca la casilla de confirmación si deseas guardar de todos modos.')
            context['show_confirm_duplicate'] = True

        return self.render_to_response(context)
    
@method_decorator(group_required('Admin'), name='dispatch')  
class TransactionDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = Transaction
    template_name = 'records/transaction_confirm_delete.html'
    success_url = reverse_lazy('record_list')
    success_message = "¡Transacción eliminada exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def post(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            try:
                if not self.test_func():
                    return JsonResponse({'success': False, 'message': 'No tienes permisos para realizar esta acción.'}, status=403)
                self.object.delete()
                messages.success(request, self.success_message)
                return JsonResponse({'success': True, 'message': self.success_message})
            except Exception as e:
                return JsonResponse({'success': False, 'message': str(e)}, status=500)
        return super().post(request, *args, **kwargs)


@method_decorator(group_required('Admin'), name='dispatch')
class AccessRequestApprovalView(LoginRequiredMixin, UserPassesTestMixin, SuccessMessageMixin, UpdateView):
    model = AccessRequest
    form_class = AccessRequestApprovalForm
    template_name = 'records/access_request_approval_modal.html'
    success_url = reverse_lazy('access_request_list')
    success_message = "¡Solicitud de acceso procesada exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            form = self.get_form()
            context = {
                'form': form,
                'title': 'Gestionar Solicitud de Acceso',
                'access_request': self.object,
                'user_to_approve': self.object.user,
            }
            html_form = render_to_string(self.template_name, context, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            access_request = self.get_object()
            action = form.cleaned_data['approval_action']
            user_to_approve = access_request.user

            if action == 'approve':
                user_to_approve.is_active = True
                user_to_approve.save()
                
                # Assign groups
                selected_groups = form.cleaned_data['groups']
                user_to_approve.groups.set(selected_groups) # Clears existing and sets new
                
                access_request.approved = True
                access_request.delete() # Delete the request after approval
                messages.success(self.request, f'Solicitud de acceso de {user_to_approve.username} aprobada y grupos asignados.')
            elif action == 'deny':
                access_request.delete() # Delete the request if denied
                messages.info(self.request, f'Solicitud de acceso de {user_to_approve.username} denegada y eliminada.')
            
            return JsonResponse({'success': True, 'message': self.success_message})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            context = {
                'form': form,
                'title': 'Gestionar Solicitud de Acceso',
                'access_request': self.get_object(),
                'user_to_approve': self.get_object().user,
            }
            html_form = render_to_string(self.template_name, context, request=self.request)
            return JsonResponse({'success': False, 'form_html': html_form})
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Gestionar Solicitud de Acceso'
        context['access_request'] = self.get_object()
        context['user_to_approve'] = self.get_object().user
        return context

@method_decorator(group_required('Admin'), name='dispatch')
class UserUpdateView(LoginRequiredMixin, UserPassesTestMixin, SuccessMessageMixin, UpdateView):
    model = User
    form_class = UserUpdateForm
    template_name = 'records/user_form.html'
    success_url = reverse_lazy('access_request_list')
    success_message = "¡Usuario actualizado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            form = self.get_form()
            html_form = render_to_string(self.template_name, {'form': form, 'title': 'Editar Usuario', 'user': self.object}, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            form.save()
            return JsonResponse({'success': True, 'message': self.success_message})
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'form_html': render_to_string(self.template_name, {'form': form, 'title': 'Editar Usuario', 'user': self.object}, request=self.request)})
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Usuario'
        return context

@method_decorator(group_required('Admin'), name='dispatch')
class UserDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = User
    template_name = 'records/user_confirm_delete.html'
    success_url = reverse_lazy('access_request_list')
    success_message = "¡Usuario eliminado exitosamente!"

    def test_func(self):
        return self.request.user.is_superuser

    def get(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            context = self.get_context_data(object=self.object)
            html_form = render_to_string(self.template_name, context, request=request)
            return HttpResponse(html_form)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            self.object = self.get_object()
            self.object.delete()
            messages.success(self.request, self.success_message)
            return JsonResponse({'success': True, 'message': self.success_message})
        return super().post(request, *args, **kwargs)

def access_denied_view(request):
    return render(request, 'records/access_denied.html')

def receipt_milestones(record, history):
    """
    Las fechas que se buscan de un vistazo: cuándo se creó el recibo y cuándo quedó en su
    estado actual (aprobado o rechazado), con quién lo hizo. Sale del historial ya cargado.

    Un recibo puede nacer aprobado (saldo a favor): entonces las dos fechas coinciden. Si el
    estado se cambió sin dejar historial (un `update()` masivo), la fecha no se inventa.
    """
    milestones = []
    oldest = history[-1] if history else None
    if oldest is not None and oldest.history_type == '+':
        milestones.append({'label': 'Creado', 'tone': 'muted', 'entry': oldest})

    status = record.payment_status
    if status != 'Pendiente' and history and history[0].payment_status == status:
        entered = None
        previous = None
        for entry in reversed(history):
            if entry.payment_status == status and previous != status:
                entered = entry
            previous = entry.payment_status
        if entered is not None:
            milestones.append({
                'label': status,
                'tone': 'ok' if status == 'Aprobado' else 'bad',
                'entry': entered,
            })
    return milestones


@login_required
@group_required('Admin', 'Validador', 'Facturador', 'Digitador', 'Contabilidad')
def receipt_history_partial(request, pk):
    """Línea de tiempo de un recibo; la pide la lista de Transacciones al desplegarlo."""
    record = get_object_or_404(FinancialRecord, pk=pk)
    history = history_with_deltas(record)
    return render(request, 'records/partials/receipt_history.html', {
        'record': record,
        'history': history,
        'milestones': receipt_milestones(record, history),
    })


@login_required
def history_record_view(request, pk):
    record = get_object_or_404(FinancialRecord, pk=pk)
    history = history_with_deltas(record)
    
    context = {
        'record': record,
        'history': history
    }
    return render(request, 'records/record_history.html', context)

@login_required
def restore_delete_record_view(request, history_id):
    if request.method == 'POST':
        history_record = get_object_or_404(FinancialRecord.history, history_id=history_id)
        
        if not request.user.is_superuser:
            message = 'No tienes permisos para restaurar registros.'
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'message': message}, status=403)
            messages.error(request, message)
            return redirect('historial_registro', pk=history_record.instance.pk)

        if not history_record.instance.transaction_id or not Transaction.objects.filter(pk=history_record.instance.transaction_id).exists():
            message = 'No se puede restaurar el recibo porque la transacción asociada ya no existe.'
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'message': message}, status=400)
            messages.error(request, message)
            return redirect('deleted_receipts_list')

        history_record.instance.save()
        message = f'Registro restaurado exitosamente a la versión del {history_record.history_date}.'
        
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': message})
        
        messages.success(request, message)
        return redirect('deleted_receipts_list')
    
    return redirect('deleted_receipts_list')

@login_required
def deleted_records_view(request):
    if not request.user.is_superuser:
        messages.error(request, 'No tienes permisos para ver esta página.')
        return redirect('record_list')
    
    # 1. Obtener todos los registros del historial marcados como eliminados ('-').
    all_deleted_records_qs = FinancialRecord.history.filter(history_type='-').order_by('-history_date')
    
    # 2. Obtener los IDs de los registros originales que fueron eliminados.
    # El campo 'id' en el modelo de historial corresponde al 'pk' del modelo original.
    deleted_record_ids = all_deleted_records_qs.values_list('id', flat=True)
    
    # 3. Identificar cuáles de esos IDs han sido restaurados (es decir, existen de nuevo en la tabla principal).
    restored_ids = FinancialRecord.objects.filter(pk__in=deleted_record_ids).values_list('pk', flat=True)
    
    # 4. Excluir los registros restaurados de la lista de eliminados.
    truly_deleted_records = all_deleted_records_qs.exclude(id__in=restored_ids)
    context = {
        'deleted_records': truly_deleted_records
    }
    return render(request, 'records/deleted_records_list.html', context)

@login_required
@user_passes_test(lambda u: u.is_superuser)
def deleted_transactions_view(request):
    # 1. Obtener todos los registros del historial de transacciones marcados como eliminados ('-').
    all_deleted_transactions_qs = Transaction.history.filter(history_type='-').order_by('-history_date')

    # 2. Obtener los IDs originales de las transacciones eliminadas.
    deleted_transaction_ids = all_deleted_transactions_qs.values_list('id', flat=True)

    # 3. Identificar cuáles de esos IDs han sido restaurados (existen de nuevo en la tabla principal).
    restored_ids = Transaction.objects.filter(pk__in=deleted_transaction_ids).values_list('pk', flat=True)

    # 4. Excluir las transacciones restauradas de la lista de eliminados.
    truly_deleted_transactions = all_deleted_transactions_qs.exclude(id__in=restored_ids)
    context = {
        'deleted_transactions': truly_deleted_transactions,
        'title': 'Transacciones Eliminadas'
    }
    return render(request, 'records/deleted_transactions_list.html', context)

@login_required
@user_passes_test(lambda u: u.is_superuser)
def restore_transaction_view(request, history_id):
    if request.method == 'POST':
        history_record = get_object_or_404(Transaction.history, history_id=history_id)
        
        history_record.instance.save()
        
        message = f'Transacción ID {history_record.instance.pk} restaurada exitosamente.'

        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': message})
        
        messages.success(request, message)
        return redirect('deleted_transactions_list')
    
    return redirect('deleted_transactions_list')

@login_required
def export_csv(request):
    """
    Export antiguo a nivel de recibo. Leía campos que se movieron a Transaction
    (status, numero_factura, facturador) y fallaba; se conserva la URL y se
    delega en el reporte detallado, que trae esas mismas columnas.
    """
    url = reverse('export_transactions_csv')
    if request.GET:
        url = f'{url}?{request.GET.urlencode()}'
    return redirect(url)

@login_required
@user_passes_test(lambda u: u.is_superuser)
def export_transactions_csv(request):
    """
    Exporta un archivo CSV detallado a nivel de recibo (FinancialRecord),
    incluyendo la información de la transacción padre.
    """
    if not request.user.is_superuser:
        messages.error(request, 'No tienes permisos para realizar esta acción.')
        return redirect('record_list')

    # 1. Filtrar las transacciones basado en los query params de la URL
    transaction_filter = TransactionFilter(request.GET, queryset=Transaction.objects.all())

    # 2. Obtener los IDs de las transacciones filtradas
    filtered_transaction_ids = transaction_filter.qs.values_list('id', flat=True)

    # 3. Obtener todos los recibos que pertenecen a esas transacciones.
    #    Usamos select_related para optimizar la consulta y evitar N+1 queries,
    #    cargando eficientemente los datos de modelos relacionados.
    receipts_queryset = FinancialRecord.objects.filter(
        transaction__id__in=filtered_transaction_ids
    ).select_related(
        'transaction',
        'transaction__cliente',
        'transaction__vendedor',
        'transaction__transaction_type',
        'banco_llegada',
        'origen_transaccion',
        'uploaded_by',
        'transaction__created_by'
    ).order_by('-transaction__date', '-id')

    header = [
        # Campos de la Transacción
        'ID Transaccion',
        'Fecha Transaccion',
        'Cliente',
        'Vendedor',
        'Tipo Transaccion',
        'Descripcion Transaccion',
        'Estado Transaccion',
        '# Factura',
        'Facturador',
        'Creado por',
        # Campos del Recibo (FinancialRecord)
        'ID Recibo',
        'Fecha Recibo',
        'Hora Recibo',
        '# Comprobante',
        'Banco Llegada',
        'Origen Transaccion',
        'Valor Recibo',
        'Estado Pago Recibo',
        'Subido por',
    ]

    def rows():
        # iterator() trae los recibos por tandas: el reporte completo no se carga
        # en memoria y se va enviando mientras se lee.
        for receipt in receipts_queryset.iterator(chunk_size=2000):
            transaction = receipt.transaction
            yield [
                # Datos de la Transacción (se repiten para cada recibo)
                transaction.unique_transaction_id,
                transaction.date.strftime('%d/%m/%Y'),
                transaction.cliente,
                transaction.vendedor.name if transaction.vendedor else '',
                transaction.transaction_type.name if transaction.transaction_type else '',
                transaction.description,
                transaction.status,
                transaction.numero_factura,
                transaction.facturador,
                transaction.created_by.username if transaction.created_by else '',
                # Datos del Recibo
                receipt.id,
                receipt.fecha.strftime('%d/%m/%Y'),
                receipt.hora.strftime('%H:%M:%S'),
                receipt.comprobante,
                receipt.banco_llegada.name if receipt.banco_llegada else '',
                receipt.origen_transaccion.name if receipt.origen_transaccion else '',
                receipt.valor,
                receipt.payment_status,
                receipt.uploaded_by.username if receipt.uploaded_by else '',
            ]

    return stream_csv('reporte_detallado_recibos.csv', header, rows(), delimiter=';', bom=True)

@user_passes_test(lambda u: u.is_superuser)
def csv_upload_view(request):
    if request.method == 'POST':
        form = CSVUploadForm(request.POST, request.FILES)
        if form.is_valid():
            csv_file = form.cleaned_data['csv_file']
            if not csv_file.name.endswith('.csv'):
                messages.error(request, 'Error: Por favor, sube un archivo CSV válido.')
                return redirect('csv_upload')
            
            try:
                # Delegamos el procesamiento a la nueva clase
                processor = CSVProcessor(csv_file)
                result = processor.process()

                # Mostramos los mensajes al usuario basados en el resultado
                messages.success(request, 'Proceso de carga masiva finalizado.')
                for msg_type, text in result.get_messages():
                    getattr(messages, msg_type)(request, text)
                
                # DEBUG: Verificar el número total de registros financieros después de la carga
                total_records = FinancialRecord.objects.count()
                logger.debug(f"DEBUG: Total FinancialRecords in DB after upload: {total_records}")

            except Exception as e:
                # Capturamos cualquier error inesperado durante el procesamiento
                messages.error(request, f'Ocurrió un error inesperado: {e}')
                # Capturamos cualquier error inesperado durante el procesamiento
                messages.error(request, f'Ocurrió un error inesperado: {e}')
            
            return redirect('record_list')
    else:
        form = CSVUploadForm()  

    return render(request, 'records/csv_upload_form.html', {'form': form})

@method_decorator(group_required('Admin'), name='dispatch')
class DuplicateAttemptsListView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    model = DuplicateRecordAttempt
    template_name = 'records/duplicate_attempts_list.html'
    context_object_name = 'attempts'
    paginate_by = 50

    def test_func(self):
        return self.request.user.is_superuser

    def get_queryset(self):
        return (DuplicateRecordAttempt.objects.filter(is_resolved=False)
                .select_related('user').order_by('-timestamp'))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Lo que la plantilla no puede leer sola del JSON: la llave con guion bajo y el
        # valor como número (para mostrarlo con separador de miles).
        existing = set(FinancialRecord.objects.filter(pk__in=[
            a.data.get('_registro_existente_pk') for a in context['attempts']
            if str(a.data.get('_registro_existente_pk') or '').isdigit()
        ]).values_list('pk', flat=True))
        for attempt in context['attempts']:
            pk = str(attempt.data.get('_registro_existente_pk') or '')
            attempt.existing_pk = int(pk) if pk.isdigit() and int(pk) in existing else None
            try:
                attempt.valor = Decimal(str(attempt.data.get('valor')))
            except (InvalidOperation, TypeError):
                attempt.valor = None
        return context

@login_required
@group_required('Admin')
@require_POST # Asegura que esta vista solo acepte peticiones POST
def resolve_duplicate_attempt(request, pk):
    # La verificación de superusuario o grupo 'Admin' ya la hacen los decoradores.
    
    attempt = get_object_or_404(DuplicateRecordAttempt, pk=pk)
    attempt.is_resolved = True
    attempt.resolved_by = request.user
    attempt.resolved_at = timezone.now() # Usar timezone.now() es mejor práctica
    attempt.save()
    messages.success(request, 'El intento de registro duplicado ha sido marcado como resuelto.')
    return redirect('duplicate_attempts_list')


class DuplicateAttemptsHistoryListView(LoginRequiredMixin, UserPassesTestMixin, FilterView):
    model = DuplicateRecordAttempt
    template_name = 'records/duplicate_attempts_history_list.html'
    context_object_name = 'attempts'
    filterset_class = DuplicateRecordAttemptFilter
    paginate_by = 50

    def test_func(self):
        return self.request.user.is_superuser

    def get_queryset(self):
        return (DuplicateRecordAttempt.objects.select_related('user', 'resolved_by')
                .order_by('-timestamp'))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        params = self.request.GET.copy()
        params.pop('page', None)
        context['querystring'] = params.urlencode()
        return context


@login_required
@group_required('Admin')
def export_duplicate_attempts_csv(request):
    if not request.user.is_superuser:
        messages.error(request, 'No tienes permisos para realizar esta acción.')
        return redirect('duplicate_attempts_history_list')

    filterset = DuplicateRecordAttemptFilter(
        request.GET,
        queryset=DuplicateRecordAttempt.objects.select_related('user', 'resolved_by').order_by('-timestamp'),
    )

    def rows():
        for attempt in filterset.qs.iterator(chunk_size=2000):
            yield [
                attempt.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                attempt.user.username,
                str(attempt.data),
                attempt.resolved_by.username if attempt.resolved_by else 'N/A',
                attempt.resolved_at.strftime('%Y-%m-%d %H:%M:%S') if attempt.resolved_at else 'N/A',
            ]

    return stream_csv(
        'duplicate_attempts.csv',
        ['Timestamp', 'User', 'Data', 'Resolved By', 'Resolved At'],
        rows(),
    )

@login_required
@never_cache
@group_required('Admin', 'Digitador')
def create_bulk_receipts(request):
    form_kwargs = {'request': request}

    if request.method == 'POST':
        # Reenvío por red inestable (doble clic, F5, retry del navegador): se
        # responde con el resultado del envío original en lugar de un error de
        # duplicado. Va ANTES de instanciar los formularios porque más abajo se
        # accede a form.errors, y eso ya dispara clean(), que escribe en BD.
        prior = already_submitted(request)
        if prior is not None:
            return duplicate_response(request, prior.token, noun='registro')

        transaction_form = TransactionForm(request.POST)
        formset = FinancialRecordFormSet(request.POST, form_kwargs=form_kwargs)

        # Variable para rastrear si hay advertencias de duplicados similares
        has_similar_duplicate_warning = False
        for form in formset:
            if 'confirm_duplicate' in form.errors:
                has_similar_duplicate_warning = True
                break

        # Validar ambos formularios
        if transaction_form.is_valid() and formset.is_valid():
            # Si hay advertencias de duplicados similares Y el usuario NO ha marcado la casilla de confirmación
            if has_similar_duplicate_warning:
                messages.warning(request, 'Se detectaron posibles duplicados. Por favor, revisa las advertencias y marca la casilla de confirmación si deseas guardar de todos modos.')
                context = {
                    'transaction_form': transaction_form,
                    'formset': formset,
                    'title': 'Nuevo Registro',
                    'show_confirm_duplicate': True # Flag para mostrar el checkbox en la plantilla
                }
                return render(request, 'records/create_bulk_receipts.html', context)

            # Si no hay errores o si los duplicados similares fueron confirmados, proceder a guardar
            try:
                with transaction.atomic():
                    claim = claim_submission(request, 'record_create')
                    new_transaction = Transaction(
                        date=transaction_form.cleaned_data['date'],
                        cliente=transaction_form.cleaned_data['cliente'],
                        vendedor=transaction_form.cleaned_data['vendedor'],
                        transaction_type=transaction_form.cleaned_data['transaction_type'],
                        expected_amount = transaction_form.cleaned_data['expected_amount'],
                        description=transaction_form.cleaned_data['description'],
                        status=transaction_form.cleaned_data['status'], # <-- CAMBIO: Usar el estado validado del formulario
                        numero_factura=transaction_form.cleaned_data['numero_factura'],
                        facturador=transaction_form.cleaned_data['facturador'],
                        created_by=request.user
                    )
                    new_transaction.save()

                    # 🔹 Aplicar abonos seleccionados a la nueva transacción
                    credit_ids_to_apply = request.POST.getlist('apply_credit')
                    if credit_ids_to_apply:
                        # Buscamos los abonos que pertenecen al cliente y no tienen transacción asignada
                        credits_to_apply = FinancialRecord.objects.filter(
                            pk__in=credit_ids_to_apply,
                            cliente=new_transaction.cliente,
                            transaction__isnull=True
                        )
                        credits_to_apply.update(transaction=new_transaction, modificado=timezone.now())

                    for form in formset:
                        if form.has_changed() and form.cleaned_data:
                            if form.cleaned_data.get('DELETE'):
                                if form.instance.pk:
                                    form.instance.delete()
                            else:
                                receipt = form.save(commit=False)
                                receipt.transaction = new_transaction
                                receipt.uploaded_by = request.user
                                receipt.save()

                                # Si un duplicado similar fue confirmado por el usuario, registrarlo como resuelto
                                if form.cleaned_data.get('confirm_duplicate'):
                                    serializable_data = {k: str(v) for k, v in form.cleaned_data.items()}
                                    DuplicateRecordAttempt.objects.create(
                                        user=request.user,
                                        data=serializable_data,
                                        attempt_type='SIMILAR',
                                        is_resolved=True, # Marcar como resuelto porque el usuario confirmó
                                        resolved_by=request.user,
                                        resolved_at=timezone.now()
                                    )

                    # Destino de un reenvío posterior: el reintento aterriza VIENDO
                    # sus recibos ya guardados, que es la información que faltaba.
                    complete_submission(
                        claim,
                        result_url=reverse('transaction_update', args=[new_transaction.pk]),
                        result_pk=new_transaction.pk,
                        result_label=new_transaction.unique_transaction_id,
                    )

            except DuplicateSubmission as exc:
                return duplicate_response(request, exc, noun='registro')

            except IntegrityError:
                messages.error(
                    request,
                    'No se pudo guardar porque uno de los recibos ya existe (misma fecha, '
                    'hora, comprobante, banco y valor). Revisa el listado de recibos; si el '
                    'recibo ya aparece ahí, no hay nada más que hacer.'
                )
                return render(request, 'records/create_bulk_receipts.html', {
                    'transaction_form': transaction_form,
                    'formset': formset,
                    'title': 'Nuevo Registro',
                })

            messages.success(request, 'Transacción y recibos guardados exitosamente.')
            return redirect('record_list')
        else:
            # Registrar en la bandeja los duplicados detectados. Solo se llega aquí
            # si la llave de idempotencia no vio un reenvío, así que un reintento por
            # red inestable ya no genera falsos positivos.
            # Segundo chequeo de reenvío. Con varios workers, dos POST del mismo formulario
            # pueden cruzarse: este pasó la fase 1 antes de que el otro confirmara, y su
            # clean() ya vio el recibo recién guardado. No es un duplicado: es el mismo envío.
            prior = already_submitted(request)
            if prior is not None:
                return duplicate_response(request, prior.token, noun='registro')
            flush_duplicate_attempts(request, formset.forms)
            messages.error(request, 'Por favor, corrija los errores en el formulario.')
            logger.debug(f"DEBUG: Transaction Form Errors: {transaction_form.errors}")
            logger.debug(f"DEBUG: Formset Errors: {formset.errors}")
            for i, form in enumerate(formset):
                if form.errors:
                    logger.debug(f"DEBUG: Form {i} Errors: {form.errors}")

            context = {
                'transaction_form': transaction_form,
                'formset': formset,
                'title': 'Nuevo Registro'
            }
            return render(request, 'records/create_bulk_receipts.html', context)

    else: # GET request
        transaction_form = TransactionForm()
        formset = FinancialRecordFormSet(queryset=FinancialRecord.objects.none(), form_kwargs=form_kwargs)

    context = {
        'transaction_form': transaction_form,
        'formset': formset,
        'title': 'Nuevo Registro'
    }
    return render(request, 'records/create_bulk_receipts.html', context)

def download_csv_template(request):
    """
    Genera y descarga una plantilla CSV para la carga masiva de registros financieros.
    """
    response  = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="csv_template.csv"'

    writer = csv.writer(response, delimiter=';')
    writer.writerow([
        'FECHA', 'HORA', '#COMPROBANTE', 'BANCO LLEGADA', 'VALOR'
    ])

    return response 


def get_effective_date_view(request):
    origen_id = request.GET.get('origen_id')
    start_date_str = request.GET.get('start_date')

    if not origen_id or not start_date_str:
        return JsonResponse({'error': 'Faltan parámetros'}, status=400)

    try:
        origen = OrigenTransaccion.objects.get(pk=origen_id)
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()

        # Tu lógica: si dias_efectivo es mayor a 1
        if origen.dias_efectivo >= 1:
            dias_efectivo = origen.dias_efectivo
            effective_date = calculate_effective_date(start_date, dias_efectivo)

            # Formateamos la fecha para mostrarla como DD/MM/YYYY
            formatted_date = effective_date.strftime('%d/%m/%Y')

            message = (
                f"Esta transacción tomará {dias_efectivo} días hábiles en procesarse. "
                f"Fecha efectiva esperada: {formatted_date}."
            )
            return JsonResponse({'message': message})
        else:
            # Si no cumple la condición, no devolvemos ningún mensaje
            return JsonResponse({'message': ''})

    except OrigenTransaccion.DoesNotExist:
        return JsonResponse({'error': 'ID de Origen inválido'}, status=404)
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Formato de fecha inválido'}, status=400)
    
@login_required
def get_available_credits(request):
    """
    Vista AJAX para obtener los abonos disponibles de un cliente.
    Devuelve un fragmento de HTML renderizado.
    """
    client_id = request.GET.get('client_id')
    credits = []
    if client_id:
        try:
            credits = FinancialRecord.objects.filter(
                cliente_id=client_id,
                payment_status__in=['Aprobado', 'Pendiente'],
                transaction__isnull=True
            )
        except (ValueError, TypeError):
            pass # Ignora si el client_id no es válido

    html = render_to_string('records/_available_credits_list.html', {'credits': credits}, request=request)
    return JsonResponse({'html': html})


@login_required
def get_client_balance(request):
    client_id = request.GET.get('client_id')
    if not client_id:
        return JsonResponse({'error': 'Client ID no proporcionado'}, status=400)
    
    try:
        client = Client.objects.get(pk=client_id)
        balance = client.available_balance
        return JsonResponse({'balance': f'{balance:,.2f}'}) # Formatted balance
    except Client.DoesNotExist:
        return JsonResponse({'error': 'Cliente no encontrado'}, status=404)
    


@login_required 
def search_clients(request):
    """
    Vista para buscar clientes vía AJAX para el autocompletado.
    Responde con una lista de objetos JSON.
    """
    # jQuery UI Autocomplete envía el término de búsqueda en el parámetro 'term'
    term = request.GET.get('term', '').strip()
    
    results = []
    if len(term) >= 2: # Empezar a buscar con al menos 2 caracteres
        clients = Client.objects.filter(
            Q(name__icontains=term) | Q(dni__icontains=term)
        ).order_by('name')[:10] # Limitar a 10 resultados para un buen rendimiento

        for client in clients:
            results.append({
                "id": client.id,
                # 'label' es lo que jQuery UI mostrará en la lista de sugerencias.
                # Usamos el __str__ del modelo que ya está bien formateado.
                "label": str(client), 
            })
            
    # safe=False es necesario para devolver una lista de objetos JSON.
    return JsonResponse(results, safe=False)

@login_required
def search_sellers(request):
    """
    Vista para buscar vendedores vía AJAX para el autocompletado.
    """
    term = request.GET.get('term', '').strip()
    results = []
    if len(term) >= 2:
        sellers = Seller.objects.filter(name__icontains=term).order_by('name')[:10]
        for seller in sellers:
            results.append({
                "id": seller.id,
                "label": seller.name,
            })
    return JsonResponse(results, safe=False)



@require_POST
@login_required
def update_credit_field(request, pk):
    """
    Vista genérica para actualizar un campo de un abono (FinancialRecord) vía AJAX.
    """
    # Solo los superusuarios pueden editar todos los campos.
    # Los validadores solo pueden cambiar 'payment_status'.
    is_validator = request.user.groups.filter(name='Validador').exists()

    try:
        data = json.loads(request.body)
        field = data.get('field')
        value = data.get('value')
        credit = get_object_or_404(FinancialRecord, pk=pk)

        # --- Lista blanca y permisos ---
        allowed_fields_superuser = [
            'fecha', 'hora', 'comprobante', 'banco_llegada', 
            'valor', 'origen_transaccion', 'payment_status'
        ]
        allowed_fields_validator = ['payment_status']

        if request.user.is_superuser:
            if field not in allowed_fields_superuser:
                return JsonResponse({'success': False, 'message': f'El campo "{field}" no es editable.'}, status=400)
        elif is_validator:
            if field not in allowed_fields_validator:
                return JsonResponse({'success': False, 'message': 'No tienes permiso para editar este campo.'}, status=403)
        else:
            return JsonResponse({'success': False, 'message': 'No tienes permiso para realizar esta acción.'}, status=403)


        # --- Validación y conversión de datos ---
        original_value = getattr(credit, field)
        try:
            if field == 'fecha':
                value = datetime.strptime(value, '%d/%m/%Y').date()
            elif field == 'hora':
                value = datetime.strptime(value, '%H:%M:%S').time()
            elif field == 'valor':
                # Limpia el valor de símbolos de moneda y comas de miles (punto)
                cleaned_value = value.replace('$', '').replace('.', '').replace(',', '.')
                value = Decimal(cleaned_value)
            elif field == 'banco_llegada':
                value = get_object_or_404(Bank, pk=value)
            elif field == 'origen_transaccion':
                value = get_object_or_404(OrigenTransaccion, pk=value)
            elif field == 'payment_status':
                if value not in [k for k, v in FinancialRecord.APROVED_CHOICES]:
                    raise ValueError('Estado de pago no válido.')
        except (ValueError, InvalidOperation, Bank.DoesNotExist, OrigenTransaccion.DoesNotExist) as e:
            return JsonResponse({'success': False, 'message': f'Valor no válido para {field}: {str(e)}'}, status=400)
        
        # --- Actualizar, guardar y devolver respuesta ---
        setattr(credit, field, value)
        credit.save()

        return JsonResponse({'success': True, 'message': f'Campo "{field}" actualizado correctamente.'})

    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'message': 'Error en el formato de la solicitud (JSON).'}, status=400)
    except Exception as e:
        return JsonResponse({'success': False, 'message': f'Error inesperado: {str(e)}'}, status=500)


@require_POST
@login_required
def update_credit_status(request, pk):
    """
    Vista para actualizar el estado de un abono (FinancialRecord) vía AJAX.
    Solo accesible por superusuarios y validadores.
    """
    # 1. Verificar permisos
    if not (request.user.is_superuser or request.user.groups.filter(name='Validador').exists()):
        return JsonResponse({'success': False, 'message': 'No tienes permiso para realizar esta acción.'}, status=403)

    # 2. Obtener el abono y el nuevo estado
    credit = get_object_or_404(FinancialRecord, pk=pk)
    new_status = request.POST.get('payment_status')
    
    # 3. Validar el nuevo estado
    valid_statuses = [choice[0] for choice in FinancialRecord.APROVED_CHOICES]
    if new_status not in valid_statuses:
        return JsonResponse({'success': False, 'message': 'Estado no válido.'}, status=400)

    # 4. Actualizar y guardar
    try:
        credit.payment_status = new_status
        credit.save()
        # Devolvemos el nuevo estado y un mensaje de éxito
        return JsonResponse({'success': True, 'new_status': credit.get_payment_status_display(), 'message': 'Estado actualizado correctamente.'})
    except Exception as e:
        return JsonResponse({'success': False, 'message': str(e)}, status=500)


@require_POST
@login_required
def toggle_credit_revisado(request, pk):
    """
    Marca/desmarca un recibo (FinancialRecord) como 'Revisado' vía AJAX.
    Solo accesible por superusuarios y grupos Validador o Contabilidad.
    """
    if not (request.user.is_superuser
            or request.user.groups.filter(name__in=['Validador', 'Contabilidad']).exists()):
        return JsonResponse({'success': False, 'message': 'No tienes permiso para realizar esta acción.'}, status=403)

    credit = get_object_or_404(FinancialRecord, pk=pk)
    credit.revisado = request.POST.get('revisado') == 'true'
    credit.save(update_fields=['revisado', 'modificado'])
    return JsonResponse({'success': True, 'revisado': credit.revisado})


class _NoSurplus(Exception):
    """La transacción no tiene excedente que convertir en saldo a favor."""


class _CreditNoteAlreadyExists(Exception):
    """El saldo a favor de esta transacción ya fue generado."""


@require_POST
@login_required
@group_required('Admin', 'Digitador')
def create_credit_note_from_surplus(request, pk):
    """
    Genera un saldo a favor a partir del excedente de una transacción.
    Implementa una lógica de doble entrada:
    1. Crea un `FinancialRecord` positivo (saldo a favor) sin transacción asignada.
    2. Crea un `FinancialRecord` negativo (ajuste) DENTRO de la transacción actual para balancearla.
    3. Vincula ambos registros para mantener la trazabilidad.

    Protección contra duplicados. Esta era la única vía que generaba duplicados
    reales y silenciosos: no pasa por ningún formulario, y la `hora` la ponía
    timezone.now(), así que el unique_together de FinancialRecord no la cubría.
    Tres capas:
    - Llave de idempotencia del envío (token del formulario).
    - select_for_update sobre la transacción, para serializar dos POST concurrentes.
    - Comprobante determinista como llave, que también protege en SQLite.
    """
    # Reenvío por red inestable: se responde con el resultado del envío original.
    prior = already_submitted(request)
    if prior is not None:
        return duplicate_response(request, prior.token, noun='saldo a favor')

    try:
        # Transacción atómica para garantizar la integridad del par saldo/ajuste.
        with transaction.atomic():
            claim = claim_submission(request, 'create_credit_note_from_surplus')

            # select_for_update serializa dos POST concurrentes sobre la MISMA
            # transacción: el segundo espera, recalcula `difference` después del
            # commit del primero y ve surplus == 0. Antes la lectura y el cálculo
            # ocurrían FUERA del atomic, y ahí estaba la carrera.
            transaction_obj = Transaction.objects.select_for_update().get(pk=pk)

            surplus = -transaction_obj.difference
            if surplus <= 0:
                raise _NoSurplus()

            # Banco y Origen por defecto para los Saldos a Favor.
            # Esto evita el error "NOT NULL constraint failed".
            saldo_favor_bank, _ = Bank.objects.get_or_create(name="SALDO A FAVOR")
            saldo_favor_origin, _ = OrigenTransaccion.objects.get_or_create(name="SALDO A FAVOR")

            # Una sola marca de tiempo para los dos registros del par: antes se
            # llamaba timezone.now() cuatro veces y podían caer en segundos distintos.
            now = timezone.now()
            fecha_actual = now.date()
            hora_actual = now.astimezone(zoneinfo.ZoneInfo("America/Bogota")).time().replace(microsecond=0)

            # El comprobante ya es determinista, así que sirve de llave de
            # idempotencia incluso en SQLite, donde select_for_update es un no-op.
            comprobante_favor = f"SF-FAVOR-{transaction_obj.unique_transaction_id}"
            comprobante_ajuste = f"SF-AJUSTE-{transaction_obj.unique_transaction_id}"

            # 1. El SALDO A FAVOR (positivo, sin transacción).
            # Este es el abono que el cliente podrá usar en el futuro.
            positive_credit, created_favor = FinancialRecord.objects.get_or_create(
                comprobante=comprobante_favor,
                defaults={
                    'cliente': transaction_obj.cliente,
                    'fecha': fecha_actual,
                    'hora': hora_actual,
                    'banco_llegada': saldo_favor_bank,
                    'origen_transaccion': saldo_favor_origin,
                    'valor': surplus,
                    'payment_status': 'Aprobado',
                    'uploaded_by': request.user,
                    'transaction': None,  # CLAVE: esto lo convierte en un saldo a favor.
                    'description': f"Saldo a favor generado por excedente en transacción {transaction_obj.unique_transaction_id}.",
                }
            )
            if not created_favor:
                raise _CreditNoteAlreadyExists()

            # 2. El AJUSTE (negativo, DENTRO de la transacción).
            # Esto balancea la transacción actual para que su diferencia sea cero.
            negative_adjustment, created_ajuste = FinancialRecord.objects.get_or_create(
                comprobante=comprobante_ajuste,
                defaults={
                    'cliente': transaction_obj.cliente,
                    'fecha': fecha_actual,
                    'hora': hora_actual,
                    'banco_llegada': saldo_favor_bank,
                    'origen_transaccion': saldo_favor_origin,
                    'valor': -surplus,  # CLAVE: valor negativo.
                    'payment_status': 'Aprobado',
                    'uploaded_by': request.user,
                    'transaction': transaction_obj,  # CLAVE: se asocia a la transacción actual.
                    'description': f"Ajuste para balancear excedente en transacción {transaction_obj.unique_transaction_id}.",
                }
            )
            if not created_ajuste:
                raise _CreditNoteAlreadyExists()

            # 3. Vincular ambos registros.
            positive_credit.linked_credit_note = negative_adjustment
            positive_credit.save(update_fields=['linked_credit_note'])
            negative_adjustment.linked_credit_note = positive_credit
            negative_adjustment.save(update_fields=['linked_credit_note'])

            complete_submission(
                claim,
                result_url=reverse('transaction_update', args=[transaction_obj.pk]),
                result_pk=positive_credit.pk,
                result_label=positive_credit.comprobante,
            )

        messages.success(
            request,
            f"Saldo a favor por valor de ${surplus:,.2f} generado exitosamente. La transacción ha sido balanceada."
        )
        return redirect('transaction_update', pk=pk)

    except DuplicateSubmission as exc:
        return duplicate_response(request, exc, noun='saldo a favor')

    except _CreditNoteAlreadyExists:
        messages.info(request, "El saldo a favor de esta transacción ya había sido generado.")
        return redirect('transaction_update', pk=pk)

    except _NoSurplus:
        messages.error(request, "No hay un excedente en esta transacción para generar un saldo a favor.")
        return redirect('transaction_update', pk=pk)

    except Transaction.DoesNotExist:
        messages.error(request, "La transacción no existe.")
        return redirect('record_list')

    except IntegrityError:
        messages.error(
            request,
            "No se pudo generar el saldo a favor porque ya existe un recibo con esos "
            "mismos datos. Revisa los recibos de la transacción."
        )
        return redirect('transaction_update', pk=pk)

    # El except genérico va AL FINAL a propósito: si queda antes, se traga las
    # excepciones de control de arriba y las convierte en "Ocurrió un error
    # inesperado", que es justo el mensaje que hacía que el digitador reintentara.
    except Exception as e:
        messages.error(request, f"Ocurrió un error inesperado: {e}")
        return redirect('transaction_update', pk=pk)



class FinancialRecordFormSet(inlineformset_factory(Transaction, FinancialRecord, form=FinancialRecordForm, extra=0, can_delete=True)):
    
    def clean(self):
        super().clean()
        for form in self.forms:
            if not form.is_valid():
                continue

            # Lógica para impedir la eliminación de un ajuste de saldo a favor en uso.
            if form.cleaned_data.get('DELETE', False):
                instance = form.instance
                # Verificamos si es un ajuste de saldo a favor (valor negativo y vinculado)
                if instance.pk and instance.valor < 0 and instance.linked_credit_note:
                    # Verificamos si su contraparte positiva (el saldo a favor) ya fue usada en otra transacción.
                    if instance.linked_credit_note.transaction is not None:
                        # Si ya fue usada, no se puede eliminar.
                        form.add_error(
                            None, # Error no asociado a un campo específico del formulario.
                            f"No se puede eliminar el ajuste '{instance.comprobante}' porque el saldo a favor correspondiente "
                            f"ya fue aplicada en la transacción {instance.linked_credit_note.transaction.unique_transaction_id}."
                        )




@login_required
def export_credits_csv(request):
    """
    Exporta los recibos (créditos/abonos) a un archivo CSV,
    respetando los filtros aplicados en la lista de recibos.
    """
    # 1. Obtenemos todos los recibos. Usamos select_related y prefetch_related
    #    para optimizar la consulta y evitar múltiples accesos a la base de datos.
    queryset = FinancialRecord.objects.select_related(
        'banco_llegada', 'uploaded_by', 'cliente', 'transaction__cliente',
        'transaction__transaction_type'
    ).order_by('-fecha', '-hora')

    # 2. Aplicamos el mismo filtro que en la vista de lista.
    #    El filtro se inicializa con los parámetros GET de la solicitud (request.GET).
    #    Esto es lo que conecta los filtros de la página con los datos a exportar.
    credit_filter = CreditFilter(request.GET, queryset=queryset)
    filtered_queryset = credit_filter.qs

    header = [
        'ID', 'Cliente', 'Fecha', 'Hora', 'Comprobante', 'Banco',
        'Valor', 'Estado de Pago', 'Subido por', 'Asociado a Transacción ID',
        'Tipo de Transacción'
    ]

    # 3. Las filas se generan y se envían por tandas (ver stream_csv).
    def rows():
        for credit in filtered_queryset.iterator(chunk_size=2000):
            yield [
                credit.id,
                credit.display_client(),  # Muestra el cliente correcto (directo o de la transacción)
                credit.fecha,
                credit.hora,
                credit.comprobante,
                credit.banco_llegada.name if credit.banco_llegada else '',
                credit.valor,
                credit.get_payment_status_display(),  # Texto legible del estado
                credit.uploaded_by.username if credit.uploaded_by else 'Sistema',
                credit.transaction.unique_transaction_id if credit.transaction else 'N/A',
                credit.transaction.transaction_type.name if credit.transaction else 'N/A',
            ]

    return stream_csv('recibos.csv', header, rows(), delimiter=';', bom=True)


@require_POST
@login_required
@user_passes_test(lambda u: u.is_superuser)
def update_credit_client(request, pk):
    """
    Vista AJAX para actualizar el cliente de un abono (FinancialRecord).
    """
    try:
        credit = get_object_or_404(FinancialRecord, pk=pk)
        data = json.loads(request.body)
        client_id = data.get('client_id')

        # Verificación CRUCIAL: No cambiar el cliente si el recibo está en una transacción.
        if credit.transaction is not None:
            return JsonResponse({
                'success': False, 
                'message': 'No se puede cambiar el cliente de un recibo que ya está asociado a una transacción.'
            }, status=400)

        new_client = get_object_or_404(Client, pk=client_id)
        
        credit.cliente = new_client
        credit.save()

        return JsonResponse({
            'success': True, 
            'message': f'El recibo ha sido reasignado a {new_client.name}.',
            'new_client_name': new_client.name,
            'new_client_dni': new_client.dni,
            'new_client_balance': f'{new_client.available_balance:,.2f}'
        })

    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'message': 'Error en el formato de la solicitud.'}, status=400)
    except Client.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'El cliente seleccionado no existe.'}, status=404)
    except Exception as e:
        return JsonResponse({'success': False, 'message': f'Error inesperado: {str(e)}'}, status=500)



# ───────────────────────── Buscador global y aviso previo de duplicados ─────────────────────────

_SEARCH_ROLES = {'Admin', 'Digitador', 'Facturador', 'Validador', 'Contabilidad'}


def _search_amount(text):
    """
    Interpreta lo escrito en el buscador como un valor en pesos ('150000', '150.000',
    '1.055.635,50'). Devuelve None si no lo parece; se exige al menos 1.000 para no
    confundir un fragmento de comprobante con un valor.
    """
    cleaned = text.replace('$', '').replace(' ', '')
    if re.fullmatch(r'\d{1,3}(\.\d{3})+(,\d{1,2})?', cleaned):
        cleaned = cleaned.replace('.', '').replace(',', '.')
    elif re.fullmatch(r'\d+([.,]\d{1,2})?', cleaned):
        cleaned = cleaned.replace(',', '.')
    else:
        return None
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    return amount if amount >= 1000 else None


@login_required
def global_search(request):
    """
    Buscador de la barra superior: transacciones (ID, factura o cliente), recibos
    (comprobante o valor exacto) y clientes. Devuelve el parcial que HTMX pinta bajo
    la caja de búsqueda; pocas filas por grupo para que responda rápido.
    """
    query = ' '.join(request.GET.get('q', '').split())
    user = request.user
    groups = user_group_names(user)
    context = {'q': query, 'searched': False}

    if (user.is_superuser or groups & _SEARCH_ROLES) and len(query) >= 2:
        context['searched'] = True
        context['transactions'] = list(
            Transaction.objects.filter(
                Q(unique_transaction_id__icontains=query) | Q(numero_factura__icontains=query)
                | Q(cliente__name__icontains=query) | Q(cliente__dni__icontains=query)
            ).select_related('cliente').order_by('-id')[:6])

        receipt_match = Q(comprobante__icontains=query)
        amount = _search_amount(query)
        if amount is not None:
            receipt_match |= Q(valor=amount)
        context['receipts'] = list(
            FinancialRecord.objects.filter(receipt_match)
            .select_related('cliente', 'transaction__cliente', 'banco_llegada')
            .order_by('-id')[:6])

        context['clients'] = list(
            Client.objects.filter(Q(name__icontains=query) | Q(dni__icontains=query))
            .order_by('name')[:5])

        context['can_edit_transaction'] = user.is_superuser or bool(
            groups & {'Digitador', 'Facturador', 'Validador'})
        context['can_open_receipt'] = user.is_superuser or bool(
            groups & {'Admin', 'Digitador', 'Validador', 'Contabilidad'})
        context['empty'] = not (context['transactions'] or context['receipts'] or context['clients'])

    return render(request, 'records/partials/search_results.html', context)


class _DuplicateProbeForm(forms.Form):
    fecha = forms.DateField()
    hora = forms.TimeField()
    banco_llegada = forms.ModelChoiceField(queryset=Bank.objects.all())
    valor = forms.DecimalField()
    comprobante = forms.CharField(required=False)


@login_required
@group_required('Admin', 'Digitador')
def check_receipt_duplicate(request):
    """
    Aviso previo mientras se digita un recibo: dice si ya existe uno igual o parecido.

    Solo lectura y sin efectos: no registra DuplicateRecordAttempt. La regla que decide
    al guardar sigue siendo FinancialRecordForm.clean(); si esa cambia, cambiar esta.
    """
    probe = _DuplicateProbeForm(request.GET)
    if not probe.is_valid():
        return JsonResponse({'status': 'incomplete'})
    data = probe.cleaned_data
    comprobante = data['comprobante'].strip()
    same = FinancialRecord.objects.filter(
        fecha=data['fecha'], hora=data['hora'],
        banco_llegada=data['banco_llegada'], valor=data['valor'])

    if comprobante:
        exact = same.filter(comprobante=comprobante).select_related('transaction').first()
        if exact:
            where = (f'en la transacción {exact.transaction.unique_transaction_id}'
                     if exact.transaction else 'como abono sin transacción')
            return JsonResponse({
                'status': 'exact',
                'message': f'Este recibo ya está registrado {where}. No se podrá guardar de nuevo.',
            })
        same = same.exclude(comprobante=comprobante)

    similar = list(same.values_list('comprobante', flat=True)[:3])
    if similar:
        return JsonResponse({
            'status': 'similar',
            'message': 'Ya hay un recibo con la misma fecha, hora, banco y valor '
                       f'(comprobante {", ".join(similar)}). Al guardar se te pedirá confirmar '
                       'que no es un duplicado.',
        })
    return JsonResponse({'status': 'none'})


# ───────────────────────── Alertas por correo (duplicados) ─────────────────────────

class DuplicateAlertForm(forms.ModelForm):
    class Meta:
        model = DuplicateAlertTemplate
        fields = ['is_active', 'recipients', 'cc', 'subject', 'body']
        widgets = {
            'recipients': forms.Textarea(attrs={'rows': 2, 'placeholder': 'auditor@lapocion.com, contabilidad@lapocion.com'}),
            'cc': forms.Textarea(attrs={'rows': 1, 'placeholder': 'Opcional'}),
            'body': forms.Textarea(attrs={'rows': 12}),
        }

    def _clean_addresses(self, field):
        addresses = DuplicateAlertTemplate.split_addresses(self.cleaned_data.get(field))
        for address in addresses:
            try:
                validate_email(address)
            except ValidationError:
                raise forms.ValidationError(f'«{address}» no es un correo válido.')
        return ', '.join(addresses)

    def clean_recipients(self):
        return self._clean_addresses('recipients')

    def clean_cc(self):
        return self._clean_addresses('cc')

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('is_active') and not cleaned.get('recipients') and 'recipients' not in self.errors:
            self.add_error('recipients', 'Para activar el aviso indica al menos un destinatario.')
        return cleaned


@login_required
@user_passes_test(lambda u: u.is_superuser)
def duplicate_alert_settings(request):
    """
    «Alertas por correo»: a quién se avisa y con qué texto cuando hay un duplicado exacto
    o un posible duplicado. «Enviar prueba» manda el correo, con datos de ejemplo, solo a
    quien lo pide.
    """
    templates = {t.key: t for t in DuplicateAlertTemplate.objects.all()}
    forms_by_key = {}

    if request.method == 'POST':
        key = request.POST.get('key')
        template = templates.get(key)
        if template is None:
            messages.error(request, 'Ese aviso no existe.')
            return redirect('duplicate_alert_settings')
        form = DuplicateAlertForm(request.POST, instance=template, prefix=key)
        if form.is_valid():
            if request.POST.get('action') == 'test':
                if not request.user.email:
                    messages.error(request, 'Tu usuario no tiene correo; no hay a dónde enviar la prueba.')
                else:
                    # Con lo que hay en pantalla, sin guardar: se prueba antes de activar.
                    draft = form.save(commit=False)
                    try:
                        alerts.build_message(draft, alerts.sample_context(), to=[request.user.email]).send()
                    except Exception as error:
                        logger.exception('Falló el correo de prueba de alertas')
                        messages.error(request, f'No se pudo enviar la prueba: {error}')
                    else:
                        if alerts.smtp_ready():
                            messages.success(request, f'Prueba enviada a {request.user.email}. No se guardaron cambios.')
                        else:
                            messages.warning(request, 'Este entorno no tiene servidor de correo configurado: '
                                                      'la prueba quedó en el log del servidor, no en tu bandeja.')
                    # Se vuelve a pintar con lo digitado, que todavía no está guardado.
                    template.refresh_from_db()
                    forms_by_key[key] = form
            else:
                saved = form.save(commit=False)
                saved.updated_by = request.user
                saved.save()
                messages.success(request, f'Aviso «{saved.get_key_display()}» guardado.')
                return redirect('duplicate_alert_settings')
        else:
            messages.error(request, 'Revisa los campos marcados.')
            forms_by_key[key] = form

    cards = []
    for key, label in DuplicateAlertTemplate.KEY_CHOICES:
        template = templates.get(key)
        if template is None:
            continue
        cards.append({
            'key': key, 'label': label, 'template': template,
            'form': forms_by_key.get(key) or DuplicateAlertForm(instance=template, prefix=key),
        })
    return render(request, 'records/duplicate_alert_settings.html', {
        'cards': cards,
        'variables': alerts.VARIABLES,
        'smtp_ready': alerts.smtp_ready(),
        'from_email': settings.DEFAULT_FROM_EMAIL,
        'site_url': alerts.site_url(),
    })


@login_required
@user_passes_test(lambda u: u.is_superuser)
def duplicate_alert_preview(request, key):
    """Vista previa del correo tal como llega, con datos de ejemplo."""
    template = get_object_or_404(DuplicateAlertTemplate, key=key)
    context = alerts.sample_context()
    return HttpResponse(a_html(alerts.render(template.body, context),
                               asunto=alerts.render(template.subject, context),
                               logo_src=static('correo/logo-pocion.png')))
