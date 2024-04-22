from Utility import Utilities

class KrogerApi:
    """
    A class to interact with the Kroger API.
    """

    def __init__(self, utilities):
        self.utilities = utilities
        self.config = "Kroger"
        self.access_token = self.utilities.get_access_token(self.config)['access_token']
        self.product_endpoint = self.utilities.get_config(self.config, "product_endpoint")

        
    def search_product(self, term=None, location_id=None, product_id=None, brand=None, fulfillment=None, start=None, limit=None):
        # create headers
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {self.access_token}',
        }

        # create params
        params = {}
        if term:
            if len(term.split()) > 8:
                print(f"Item exceeds the 8 word limit for searching")
                term = ' '.join(term.split()[:8])
                print(f"Using truncated term: {term}")
            params['filter.term'] = term
        if location_id:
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
            
        try:
            response = self.utilities.rest_get(self.config,self.product_endpoint, headers=headers, params=params)
            return response
        except Exception as e:
            self.utilities.handle_request_exception(e)
    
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
        filtered_list = [product for product in product_list if product['Stock'] != 'LOW']

        for product in filtered_list:
            if product['Price'] is not None:
                product['Price/Size'] = self.utilities.calculate_price_per_size(product['Price'],product['Size'] if product['Size'] else 1)
            else:
                product['Price/Size'] = 0  

        if filtered_list:
            non_zero_prices = [product for product in filtered_list if product['Price/Size'] != 0]
            if non_zero_prices:
                best_product = min(non_zero_prices, key=lambda x: x['Price/Size'])
            else:
                best_product = filtered_list[0]
            return best_product
        else:
            return None


def main():
    utilities = Utilities()
    kroger = KrogerAPI(utilities)
    product_results = kroger.search_product(term='frozen corn')
    product_list = kroger.extract_product_info(product_results)
    print(kroger.item_selector(product_list))

if __name__ == '__main__':
    main()