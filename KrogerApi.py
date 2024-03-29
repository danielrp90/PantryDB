import requests
import base64
import configparser
import os

class KrogerAPI:
    """
    A class to interact with the Kroger API.
    """

    def __init__(self, client_id, client_secret, scope='product.compact'):
        """
        Initialize the KrogerAPI class with the client_id, client_secret, and scope.

        :param client_id: The client ID for the Kroger API.
        :param client_secret: The client secret for the Kroger API.
        :param scope: The scope for the Kroger API. Defaults to 'product.compact'.
        """
        self.client_id = client_id
        self.client_secret = client_secret
        self.scope = scope
        
    def handle_request_exception(self, exception):
        if isinstance(exception, requests.exceptions.HTTPError):
            print(f"HTTP Error: {exception}")
        elif isinstance(exception, requests.exceptions.ConnectionError):
            print(f"Error Connecting: {exception}")
        elif isinstance(exception, requests.exceptions.Timeout):
            print(f"Timeout Error: {exception}")
        elif isinstance(exception, requests.exceptions.RequestException):
            print(f"Something went wrong: {exception}")
        else:
            print(f"An unexpected error occurred: {exception}")
            
    def get_access_token(self):
        """
        Get an access token from the Kroger API.

        :return: A dictionary containing the response from the Kroger API.
        """
        # encode client_id and client_secret
        auth_str = f'{self.client_id}:{self.client_secret}'
        encoded_auth = base64.b64encode(auth_str.encode()).decode()

        # create headers
        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Authorization': f'Basic {encoded_auth}',
        }

        # create body
        body = {
            'grant_type': 'client_credentials',
            'scope': self.scope,
        }

        max_attempts = 3
        attempts = 0
        while attempts < max_attempts:
            try:
                # send request
                response = requests.post('https://api-ce.kroger.com/v1/connect/oauth2/token', headers=headers, data=body)
                response.raise_for_status()
            except requests.exceptions as e:
                self.handle_request_exception(e)

            # check for "invalid_token" error
            if response.status_code == 401:
                err_data = response.json()
                if err_data.get('error') == 'invalid_token':
                    print("The access token is invalid or has expired")
                    # handle error (e.g., by refreshing the token)
                    # ...
                else:
                    print("Unexpected error:", err_data)
                    break
            else:
                # if the response is not an error, return the token
                return response.json()
            attempts += 1

        # if all attempts fail, raise an exception
        response.raise_for_status()

    def search_product(self, access_token, term=None, location_id=None, product_id=None, brand=None, fulfillment=None, start=None, limit=None):
        """
        Search for a product using the access token.

        :param access_token: The access token for the Kroger API.
        :param term: A search term to filter product results.
        :param location_id: The locationId of the location.
        :param product_id: The productId of the products(s) to return.
        :param brand: The brand name of the products to return.
        :param fulfillment: The available fulfillment types of the product(s) to return.
        :param start: The number of products to skip.
        :param limit: The number of products to return.
        :return: A dictionary containing the response from the Kroger API.
        """
        # create headers
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {access_token}',
        }

        # create params
        params = {}
        if term:
            if term and len(term.split()) > 8:
                print(f"Item exceeds the 8 word limit for searching")
                term = ' '.join(term.split()[:8])
                print(f"Using truncated term: {term}")
            params['filter.term'] = term
        if location_id:
            # params['filter.locationId'] = '01600264'
            pass
        if product_id:
            params['filter.productId'] = product_id
        if brand:
            params['filter.brand'] = brand
        if fulfillment:
            params['filter.fulfillment'] = 'ais'
        if start:
            params['filter.start'] = start
        if limit:
            params['filter.limit'] = limit

        attempts = 0
        while attempts < 2:
            try:
                # send request
                response = requests.get('https://api-ce.kroger.com/v1/products?filter.locationId=01600264', headers=headers, params=params)
                response.raise_for_status()
            except Exception as e:
                self.handle_request_exception(e)

            # check for "invalid_token" error
            if response.status_code == 401:
                err_data = response.json()
                if err_data.get('error') == 'invalid_token':
                    access_token = self.get_access_token()
                    headers['Authorization'] = f'Bearer {access_token}'
                else:
                    print("Unexpected error:", err_data)
                    break
            else:
                return response.json()

            attempts += 1

        # if all attempts fail, raise an exception
        response.raise_for_status()
    
    def extract_product_info(self, product_results):
        product_list = []
        if isinstance(product_results, dict):
            for product in product_results.get('data', []):
                try:
                    product_dict = {
                        'Product ID': product.get('productId'),
                        'Category': (product.get('aisleLocations', [{}])[0].get('description') if product.get('aisleLocations', [{}]) and 'AISLE' not in product.get('aisleLocations', [{}])[0].get('description', '') else product.get('categories', 'Unknown')),
                        'Description': product.get('description'),
                        'Price': product['items'][0].get('price', {}).get('regular') if product.get('items') else None,
                        'Size': product['items'][0].get('size') if product.get('items') else None,
                        'Stock': product['items'][0].get('inventory', {}).get('stockLevel') if product.get('items') else None,
                    }
                    product_list.append(product_dict)
                except:
                    pass
        return product_list
        
    def item_selector(self, product_list):
        """
        Selects the best item from the product list based on the lowest price per size and availability.

        Args:
            product_list (list): A list of dictionaries, each representing a product.

        Returns:
            dict: The best product based on the criteria.
        """
        filtered_list = [product for product in product_list if product['Stock'] != 'LOW']

        for product in filtered_list:
            if product['Price'] is not None:
                product['Price/Size'] = calculate_price_per_size(product['Price'],product['Size'] if product['Size'] else 1)
            else:
                product['Price/Size'] = 0  # Set to 0 if price or size is None

        if filtered_list:
            non_zero_prices = [product for product in filtered_list if product['Price/Size'] != 0]
            if non_zero_prices:
                best_product = min(non_zero_prices, key=lambda x: x['Price/Size'])
            else:
                best_product = filtered_list[0]
            return best_product
        else:
            return None
# Conversion factors 
CONVERSION_FACTORS = {
    'oz': 1,
    'lb': 16,
    'gal': 128,
    'liter': 33.814,
    'kg': 56.323,
    'pt': 16,  # 1 pint = 16 oz
    'qt': 32,  # 1 quart = 32 oz
    'ft': 1,
}

def convert_size(size_str, conversion_factors=CONVERSION_FACTORS):
    """
    Calculates the price per size for a given price and size.

    Args:
        price (float): The price of the item.
        size (str): The size of the item.

    Returns:
        float: The price per size.
    """
    size_parts = size_str.split()
    if len(size_parts) == 2:
        if 'ct' in size_parts or 'pk' in size_parts or 'in' in size_parts:
            size_int = int(size_parts[0])
        else:
            size_int = float(size_parts[0]) * conversion_factors[size_parts[1].lower()]
    else:
        size_int = int(size_parts[0])
    return size_int

def parse_size(size):
    """
    Parses a size string into a list of sizes.

    Args:
        size (str): The size string to parse.

    Returns:
        list: A list of sizes.
    """
    size_list = []
    if " " in size:
        space_split_list = size.split()
        if '/' in space_split_list[0]:
            fraction_parts = space_split_list[0].split('/')
            decimal_value = float(fraction_parts[0]) / float(fraction_parts[1])
            size_list.append(str(decimal_value) + ' ' + space_split_list[1])
        elif len(space_split_list) == 2:
            size_list.append(size)
        elif '/' in space_split_list:
            size_parts = size.split('/')
            size_list.append(size_parts[0].strip())
            size_list.append(size_parts[1].strip())
    else:
        size_list.append(size)
    return size_list

def calculate_price_per_size(price, size):
    """
    Calculates the price per size for a given price and size.

    Args:
        price (float): The price of the item.
        size (str): The size of the item.

    Returns:
        float: The price per size.
    """
    size_list = parse_size(size)
    price_per_size = price
    for size in size_list:
        size_int = convert_size(size)
        price_per_size = price_per_size / size_int
    return price_per_size


def main():
    config = configparser.ConfigParser()
    config_file = os.path.join(os.path.dirname(__file__), 'config.ini')
    config.read(config_file)

    # create an instance of the KrogerAPI class
    client_id = config['Kroger']['client_id']
    client_secret = config['Kroger']['client_secret']
    scope = config['Kroger']['scope']
    kroger = KrogerAPI(client_id, client_secret, scope=scope)
    access_token = kroger.get_access_token()['access_token']
    product_results = kroger.search_product(access_token, term='frozen corn')
    product_list = kroger.extract_product_info(product_results)
    print(kroger.item_selector(product_list))

if __name__ == '__main__':
    main()